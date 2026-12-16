"""
SCORM 1.2 / 2004 run-time rules that don't need the database:
time formats, status/score extraction from a committed CMI snapshot, and
the CMI values to preload when a learner (re)launches a SCO.

CMI data travels as a "flattened" dict: {"cmi.core.lesson_status": "passed", ...}.
"""

from __future__ import annotations

import re

# ── Durations ────────────────────────────────────────────────────────────────

_SCORM12_TIME = re.compile(r"^(\d{1,4}):(\d{2}):(\d{2}(?:\.\d{1,2})?)$")
_ISO_DURATION = re.compile(
    r"^P(?:(?P<y>\d+(?:\.\d+)?)Y)?(?:(?P<mo>\d+(?:\.\d+)?)M)?(?:(?P<d>\d+(?:\.\d+)?)D)?"
    r"(?:T(?:(?P<h>\d+(?:\.\d+)?)H)?(?:(?P<mi>\d+(?:\.\d+)?)M)?(?:(?P<s>\d+(?:\.\d+)?)S)?)?$"
)


def parse_duration(value: str | None) -> float:
    """Seconds from a SCORM 1.2 'HHHH:MM:SS.SS' or SCORM 2004 ISO-8601 duration. Bad input -> 0."""
    if not value:
        return 0.0
    value = str(value).strip()
    m = _SCORM12_TIME.match(value)
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    m = _ISO_DURATION.match(value)
    if m and value not in ("P", "PT"):
        g = {k: float(v) if v else 0.0 for k, v in m.groupdict().items()}
        # Years/months have no fixed length; use the conventional 365/30 days.
        days = g["y"] * 365 + g["mo"] * 30 + g["d"]
        return days * 86400 + g["h"] * 3600 + g["mi"] * 60 + g["s"]
    return 0.0


def format_duration(seconds: float, version: str) -> str:
    seconds = max(0.0, float(seconds or 0))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if version == "1.2":
        return f"{min(int(hours), 9999):04d}:{int(minutes):02d}:{secs:05.2f}"
    return f"PT{int(hours)}H{int(minutes)}M{secs:.2f}S"


# ── Status / score from a committed snapshot ─────────────────────────────────


def _num(value) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def summarize(version: str, cmi: dict, mastery_score: float | None = None) -> dict:
    """
    Pull the reportable fields out of a flattened CMI snapshot and decide
    whether the SCO counts as complete for course progress.

    Complete means:
    - SCORM 1.2: lesson_status is "completed" or "passed"
      ("failed" does not count; a mastery score turns a score into passed/failed).
    - SCORM 2004: success_status "passed", or completion_status "completed"
      without a "failed" success status.
    """
    get = cmi.get
    if version == "1.2":
        lesson_status = (get("cmi.core.lesson_status") or "").lower()
        score_raw = _num(get("cmi.core.score.raw"))
        if mastery_score is not None and score_raw is not None and lesson_status in ("completed", "incomplete", ""):
            # SCORM 1.2 RTE 3.4.4: with a mastery score the LMS sets passed/failed from the score.
            lesson_status = "passed" if score_raw >= mastery_score else "failed"
        completion = {"completed": "completed", "passed": "completed", "failed": "completed"}.get(
            lesson_status, "incomplete" if lesson_status else "not attempted"
        )
        success = {"passed": "passed", "failed": "failed"}.get(lesson_status, "unknown")
        score_min, score_max = _num(get("cmi.core.score.min")), _num(get("cmi.core.score.max"))
        # SCORM 1.2 has no scaled score; derive one when the range is known.
        scaled = None
        low = score_min or 0
        if score_raw is not None and score_max is not None and score_max != low:
            scaled = (score_raw - low) / (score_max - low)
        return {
            "lesson_status": lesson_status,
            "completion_status": completion,
            "success_status": success,
            "score_raw": score_raw,
            "score_min": score_min,
            "score_max": score_max,
            "score_scaled": scaled,
            "location": get("cmi.core.lesson_location") or "",
            "exit_value": (get("cmi.core.exit") or "").lower(),
            "session_seconds": parse_duration(get("cmi.core.session_time")),
            "is_complete": lesson_status in ("completed", "passed"),
        }

    completion = (get("cmi.completion_status") or "unknown").lower()
    success = (get("cmi.success_status") or "unknown").lower()
    return {
        "lesson_status": "",
        "completion_status": completion,
        "success_status": success,
        "score_raw": _num(get("cmi.score.raw")),
        "score_min": _num(get("cmi.score.min")),
        "score_max": _num(get("cmi.score.max")),
        "score_scaled": _num(get("cmi.score.scaled")),
        "location": get("cmi.location") or "",
        "exit_value": (get("cmi.exit") or "").lower(),
        "session_seconds": parse_duration(get("cmi.session_time")),
        "is_complete": success == "passed" or (completion == "completed" and success != "failed"),
    }


# ── Values to preload on launch ──────────────────────────────────────────────

# Elements the LMS owns, or that describe a single session. They are never
# replayed from the stored snapshot; they're set fresh on every launch.
_LMS_OWNED_KEYS = {
    # SCORM 1.2
    "cmi.core.student_id", "cmi.core.student_name", "cmi.core.credit", "cmi.core.entry",
    "cmi.core.total_time", "cmi.core.lesson_mode", "cmi.core.exit", "cmi.core.session_time",
    # SCORM 2004
    "cmi.learner_id", "cmi.learner_name", "cmi.credit", "cmi.mode", "cmi.entry", "cmi.total_time",
    "cmi.exit", "cmi.session_time", "cmi.scaled_passing_score", "cmi.completion_threshold",
    "cmi.max_time_allowed", "cmi.time_limit_action",
    # both
    "cmi.launch_data",
}
_LMS_OWNED_PREFIXES = ("cmi.student_data.", "cmi.comments_from_lms.")
_META_KEY = re.compile(r"\._(count|children|version)$")


def initial_cmi(
    version: str,
    stored: dict,
    *,
    learner_id: str,
    learner_name: str,
    entry: str,
    total_seconds: float,
    credit: bool,
    launch_data: str = "",
    mastery_score: float | None = None,
    max_time_allowed: str = "",
    time_limit_action: str = "",
    completion_threshold: str = "",
) -> dict:
    """Flattened CMI to load into the run-time before Initialize/LMSInitialize."""
    replay = {}
    for key, value in (stored or {}).items():
        if (
            not key.startswith("cmi.")
            or _META_KEY.search(key)
            or key in _LMS_OWNED_KEYS
            or key.startswith(_LMS_OWNED_PREFIXES)
        ):
            continue
        if version == "1.2" and key.startswith("cmi.interactions."):
            continue  # write-only in SCORM 1.2; can't be read back
        replay[key] = value

    if version == "1.2":
        replay.update({
            "cmi.core.student_id": learner_id,
            "cmi.core.student_name": learner_name,
            "cmi.core.entry": entry,
            "cmi.core.total_time": format_duration(total_seconds, "1.2"),
            "cmi.core.credit": "credit" if credit else "no-credit",
            "cmi.core.lesson_mode": "normal" if credit else "browse",
        })
        if launch_data:
            replay["cmi.launch_data"] = launch_data
        if mastery_score is not None:
            replay["cmi.student_data.mastery_score"] = str(mastery_score)
        if max_time_allowed:
            replay["cmi.student_data.max_time_allowed"] = max_time_allowed
        if time_limit_action:
            replay["cmi.student_data.time_limit_action"] = time_limit_action
        return replay

    replay.update({
        "cmi.learner_id": learner_id,
        "cmi.learner_name": learner_name,
        "cmi.entry": entry,
        "cmi.total_time": format_duration(total_seconds, "2004"),
        "cmi.credit": "credit" if credit else "no-credit",
        "cmi.mode": "normal" if credit else "browse",
    })
    if launch_data:
        replay["cmi.launch_data"] = launch_data
    if completion_threshold:
        replay["cmi.completion_threshold"] = completion_threshold
    if max_time_allowed:
        replay["cmi.max_time_allowed"] = max_time_allowed
    if time_limit_action:
        replay["cmi.time_limit_action"] = time_limit_action
    return replay


def learner_name_for(full_name: str) -> str:
    """SCORM convention is 'Last, First'."""
    parts = (full_name or "").strip().split()
    if len(parts) >= 2:
        return f"{parts[-1]}, {' '.join(parts[:-1])}"
    return full_name or ""
