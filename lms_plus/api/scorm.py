"""
SCORM 1.2 / 2004 player back end.

The lms_plus player page (www/scorm_player) runs the scorm-again run-time in
the browser. This module gives it:

- get_launch(chapter)                  -> package structure + per-SCO status
- get_sco_state(chapter, sco_id)       -> the CMI values to preload, and the attempt to write to
- commit(...)                          -> persist a CMI snapshot (called by scorm-again on every commit)
- scorm_report(...)                    -> attempts for managers (scoped like the other reports)

Rules
- Only someone who may open the chapter's lesson (core can_access_lesson) and
  passes lms_plus prerequisites can launch. Enrolled learners are tracked
  ("credit"); instructors/moderators previewing are not ("browse" mode).
- An attempt is resumed until it ends complete without a suspend; then the
  next launch starts a new attempt.
- Time accumulates per session (a new session_id per page load), so repeated
  commits within one session never double count.
- When every launchable item in the chapter is complete, the chapter's lesson
  is marked Complete through core LMS save_progress, so course progress,
  certificates and badges work unchanged.
"""

from __future__ import annotations

import json
import os
import posixpath

import frappe
from frappe import _
from frappe.utils import now_datetime

from lms_plus.api.permissions import get_visible_members
from lms_plus.scorm.manifest import LaunchItem, ManifestError, PackageInfo, parse_manifest
from lms_plus.scorm.runtime import initial_cmi, learner_name_for, summarize

MAX_CMI_BYTES = 2 * 1024 * 1024  # SCORM 2004 suspend_data alone may be 64k chars; leave room for interactions
# Bump PARSER_VERSION whenever manifest parsing changes, so packages already
# cached under the old parser are re-read.
PARSER_VERSION = 2
_CACHE_KEY = "lms_plus:scorm_package:v{version}:{chapter}:{modified}"


# ── Package & access ─────────────────────────────────────────────────────────


def _get_scorm_chapter(chapter: str):
    doc = frappe.get_cached_doc("Course Chapter", chapter)
    if not doc.is_scorm_package or not doc.manifest_file:
        frappe.throw(_("This chapter is not a SCORM package."), frappe.DoesNotExistError)
    return doc


def _manifest_disk_path(manifest_url: str) -> str:
    """manifest_file is stored as '/scorm/<course>/<title>/.../imsmanifest.xml'."""
    rel = manifest_url.lstrip("/")
    for base in ("private", "public"):
        root = os.path.realpath(frappe.get_site_path(base, "scorm"))
        path = os.path.realpath(frappe.get_site_path(base, rel))
        if path.startswith(root + os.sep) and os.path.isfile(path):
            return path
    frappe.throw(_("SCORM package files are missing. Please re-upload the package."))


def get_package(chapter_doc) -> PackageInfo:
    key = _CACHE_KEY.format(version=PARSER_VERSION, chapter=chapter_doc.name, modified=chapter_doc.modified)
    cached = frappe.cache.get_value(key)
    if cached:
        info = PackageInfo(**{k: v for k, v in cached.items() if k != "items"})
        info.items = [LaunchItem(**i) for i in cached["items"]]
        return info
    with open(_manifest_disk_path(chapter_doc.manifest_file), "rb") as f:
        try:
            info = parse_manifest(f.read())
        except ManifestError as e:
            frappe.throw(_("This SCORM package can't be played: {0}").format(str(e)))
    frappe.cache.set_value(key, info.as_dict(), expires_in_sec=24 * 3600)
    return info


def _launch_url(chapter_doc, item) -> str:
    base = posixpath.dirname(chapter_doc.manifest_file)
    return posixpath.join(base, item.href)


def _chapter_lesson(chapter_doc) -> str | None:
    rows = sorted(chapter_doc.lessons or [], key=lambda r: r.idx)
    return rows[0].lesson if rows else None


def _check_access(chapter_doc) -> tuple[str, bool]:
    """Returns (lesson, credit). Throws if the user may not open this chapter."""
    from lms.lms.permissions import can_access_lesson

    from lms_plus.api.access import check_course_access

    lesson = _chapter_lesson(chapter_doc)
    if not lesson or not can_access_lesson(lesson):
        frappe.throw(_("Please enroll in this course to open this lesson."), frappe.PermissionError)

    gate = check_course_access(chapter_doc.course)
    if not gate.get("allowed"):
        frappe.throw(
            _("Complete {0} first to unlock this course.").format(gate.get("prerequisite_title")),
            frappe.PermissionError,
        )

    enrolled = frappe.db.exists(
        "LMS Enrollment", {"course": chapter_doc.course, "member": frappe.session.user}
    )
    return lesson, bool(enrolled)


def _find_item(info: PackageInfo, sco_id: str):
    for item in info.items:
        if item.identifier == sco_id:
            return item
    frappe.throw(_("Unknown SCO {0}").format(sco_id), frappe.ValidationError)


# ── Attempts ─────────────────────────────────────────────────────────────────


def _latest_attempt(member: str, chapter: str, sco_id: str):
    name = frappe.db.get_value(
        "LMS Plus SCORM Attempt",
        {"member": member, "chapter": chapter, "sco_id": sco_id},
        "name",
        order_by="attempt desc",
    )
    return frappe.get_doc("LMS Plus SCORM Attempt", name) if name else None


def _attempt_finished(att) -> bool:
    """An attempt ends when it was completed and the learner didn't suspend it."""
    return bool(att.is_complete) and att.exit_value != "suspend"


def _sco_status(member: str, chapter: str) -> dict[str, dict]:
    """Best result per SCO across attempts: complete if any attempt completed."""
    rows = frappe.get_all(
        "LMS Plus SCORM Attempt",
        filters={"member": member, "chapter": chapter},
        fields=["sco_id", "is_complete", "completion_status", "success_status", "score_raw", "attempt"],
        order_by="attempt asc",
    )
    out: dict[str, dict] = {}
    for r in rows:
        best = out.setdefault(r.sco_id, {"is_complete": 0, "attempts": 0})
        best["attempts"] = max(best["attempts"], r.attempt)
        best["is_complete"] = best["is_complete"] or r.is_complete
        best.update(
            completion_status=r.completion_status, success_status=r.success_status, score_raw=r.score_raw
        )
    return out


# ── Whitelisted API ──────────────────────────────────────────────────────────


@frappe.whitelist()
def get_launch(chapter: str) -> dict:
    chapter_doc = _get_scorm_chapter(chapter)
    _lesson, credit = _check_access(chapter_doc)
    info = get_package(chapter_doc)
    status = _sco_status(frappe.session.user, chapter) if credit else {}
    return {
        "chapter": chapter_doc.name,
        "chapter_title": chapter_doc.title,
        "course": chapter_doc.course,
        "course_title": frappe.db.get_value("LMS Course", chapter_doc.course, "title"),
        "version": info.version,
        "tracked": credit,
        "items": [
            {
                "identifier": i.identifier,
                "title": i.title,
                "depth": i.depth,
                "scorm_type": i.scorm_type,
                "url": _launch_url(chapter_doc, i),
                "is_complete": bool(status.get(i.identifier, {}).get("is_complete")),
                "attempts": status.get(i.identifier, {}).get("attempts", 0),
            }
            for i in info.items
        ],
    }


@frappe.whitelist()
def get_sco_state(chapter: str, sco_id: str) -> dict:
    chapter_doc = _get_scorm_chapter(chapter)
    lesson, credit = _check_access(chapter_doc)
    info = get_package(chapter_doc)
    item = _find_item(info, sco_id)
    user = frappe.session.user
    full_name = frappe.db.get_value("User", user, "full_name") or user

    att = None
    stored, entry, total = {}, "ab-initio", 0.0
    if credit:
        att = _latest_attempt(user, chapter, sco_id)
        if att and not _attempt_finished(att):
            stored = json.loads(att.cmi_data or "{}")
            if not att.session_count:
                entry = "ab-initio"  # opened before but never ran: still a first launch
            elif att.exit_value == "suspend":
                entry = "resume"
            else:
                entry = ""
            total = att.total_time_seconds or 0
        else:
            att = frappe.get_doc({
                "doctype": "LMS Plus SCORM Attempt",
                "member": user,
                "course": chapter_doc.course,
                "chapter": chapter,
                "lesson": lesson,
                "sco_id": sco_id,
                "sco_title": item.title,
                "attempt": (att.attempt + 1) if att else 1,
                "scorm_version": info.version,
                "started_on": now_datetime(),
                "completion_status": "not attempted",
                "success_status": "unknown",
            }).insert(ignore_permissions=True)

    if item.scorm_type != "sco" and att and not att.is_complete:
        # Assets have no run-time API: launching one counts as completing it.
        _apply_summary(att, {"completion_status": "completed", "is_complete": True}, info, {}, None)
        att.save(ignore_permissions=True)
        _rollup_chapter(chapter_doc, lesson, info)

    return {
        "attempt": att.name if att else None,
        "attempt_no": att.attempt if att else 0,
        "tracked": credit,
        "version": info.version,
        "url": _launch_url(chapter_doc, item),
        "scorm_type": item.scorm_type,
        "mastery_score": item.mastery_score,
        "cmi": initial_cmi(
            info.version,
            stored,
            learner_id=user,
            learner_name=learner_name_for(full_name),
            entry=entry,
            total_seconds=total,
            credit=credit,
            launch_data=item.launch_data,
            mastery_score=item.mastery_score,
            max_time_allowed=item.max_time_allowed,
            time_limit_action=item.time_limit_action,
            completion_threshold=item.completion_threshold,
        ),
    }


@frappe.whitelist(methods=["POST"])
def commit(attempt: str, session_id: str, cmi: str | dict, terminate: int | bool = 0) -> dict:
    """
    Save a flattened CMI snapshot for an attempt the caller owns.
    Returns the shape scorm-again expects: {"result": true, "errorCode": 0}.
    """
    if not attempt:
        # Untracked (preview) launches have no attempt; accept and discard.
        return {"result": True, "errorCode": 0}

    raw = cmi if isinstance(cmi, str) else json.dumps(cmi)
    if len(raw.encode()) > MAX_CMI_BYTES:
        frappe.throw(_("SCORM data is too large to save."))
    data = json.loads(raw) if isinstance(cmi, str) else cmi
    if not isinstance(data, dict):
        frappe.throw(_("Invalid SCORM data."))

    att = frappe.get_doc("LMS Plus SCORM Attempt", attempt, for_update=True)
    if att.member != frappe.session.user:
        frappe.throw(_("Not your attempt."), frappe.PermissionError)

    chapter_doc = _get_scorm_chapter(att.chapter)
    lesson, credit = _check_access(chapter_doc)
    if not credit:
        return {"result": True, "errorCode": 0}

    info = get_package(chapter_doc)
    item = _find_item(info, att.sco_id)

    # Keep only CMI keys; scorm-again may include non-CMI metadata.
    data = {k: v for k, v in data.items() if isinstance(k, str) and k.startswith(("cmi.", "adl."))}
    summary = summarize(info.version, data, item.mastery_score)
    _apply_summary(att, summary, info, data, session_id)
    att.terminated = 1 if frappe.utils.cint(terminate) else 0
    att.save(ignore_permissions=True)

    _rollup_chapter(chapter_doc, lesson, info)
    return {"result": True, "errorCode": 0}


def _apply_summary(att, summary: dict, info: PackageInfo, data: dict, session_id: str | None):
    now = now_datetime()
    was_complete = bool(att.is_complete)

    if session_id is not None:
        if att.session_id != session_id:
            # New session: bank the previous session's time.
            att.prior_sessions_seconds = (att.prior_sessions_seconds or 0) + (att.session_seconds or 0)
            att.session_seconds = 0
            att.session_id = session_id
            att.session_count = (att.session_count or 0) + 1
        # session_time is cumulative within a session; keep the largest value seen.
        att.session_seconds = max(att.session_seconds or 0, summary.get("session_seconds") or 0)
        att.total_time_seconds = (att.prior_sessions_seconds or 0) + att.session_seconds

    for field in (
        "completion_status", "success_status", "lesson_status",
        "score_raw", "score_min", "score_max", "score_scaled", "location", "exit_value",
    ):
        if field in summary:
            setattr(att, field, summary[field])

    # Completion is sticky within an attempt: a later "incomplete" doesn't undo it.
    att.is_complete = 1 if (was_complete or summary.get("is_complete")) else 0
    if att.is_complete and not att.completed_on:
        att.completed_on = now
    if data:
        merged = json.loads(att.cmi_data or "{}")
        merged.update(data)
        att.cmi_data = json.dumps(merged, separators=(",", ":"))
    att.scorm_version = info.version
    att.last_accessed_on = now


def _rollup_chapter(chapter_doc, lesson: str, info: PackageInfo):
    """
    Mark the chapter's lesson complete in core LMS once every item is complete.

    Core save_progress recalculates course progress, so it's only called when
    something changes for core: the first visit (records the lesson as started
    and as the learner's current lesson) and when the chapter becomes complete.
    """
    from lms.lms.doctype.course_lesson.course_lesson import save_progress

    core_status = frappe.db.get_value(
        "LMS Course Progress", {"lesson": lesson, "member": frappe.session.user}, "status"
    )
    if core_status == "Complete":
        return

    status = _sco_status(frappe.session.user, chapter_doc.name)
    all_done = all(status.get(i.identifier, {}).get("is_complete") for i in info.items)
    if all_done or not core_status:
        save_progress(lesson, chapter_doc.course, scorm_details={"is_complete": all_done, "scorm_content": ""})


@frappe.whitelist()
def scorm_report(course: str | None = None, chapter: str | None = None, member: str | None = None) -> list[dict]:
    """Attempts for LMS admins (everyone) and Team Managers (their team)."""
    filters: dict = {}
    if course:
        filters["course"] = course
    if chapter:
        filters["chapter"] = chapter
    if member:
        filters["member"] = member

    visible = get_visible_members()
    if visible is not None:
        if not visible:
            return []
        allowed = sorted(visible if not member else visible & {member})
        if not allowed:
            return []
        filters["member"] = ["in", allowed]

    return frappe.get_all(
        "LMS Plus SCORM Attempt",
        filters=filters,
        fields=[
            "member", "member_name", "course", "chapter", "sco_id", "sco_title", "attempt",
            "scorm_version", "is_complete", "completion_status", "success_status", "lesson_status",
            "score_raw", "score_min", "score_max", "score_scaled", "total_time_seconds",
            "session_count", "started_on", "last_accessed_on", "completed_on",
        ],
        order_by="member asc, chapter asc, sco_id asc, attempt asc",
        ignore_permissions=True,
    )
