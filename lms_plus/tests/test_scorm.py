"""
SCORM player back end: launch access, attempts, time, completion roll-up.

Packages are generated in code and uploaded through core LMS's own
upsert_chapter, so this also covers the hand-off to core course progress.

Run with:
    bench --site <site> run-tests --app lms_plus --module lms_plus.tests.test_scorm
"""

import io
import os
import shutil
import zipfile

import frappe
from frappe.tests import IntegrationTestCase

from lms_plus.api import scorm
from lms_plus.scorm.manifest import parse_manifest
from lms_plus.scorm.runtime import parse_duration

LEARNER = "scorm.learner@example.com"
OUTSIDER = "scorm.outsider@example.com"

MANIFEST_12 = """<?xml version="1.0"?>
<manifest identifier="m12" version="1" xmlns="http://www.imsproject.org/xsd/imscp_rootv1p1p2"
  xmlns:adlcp="http://www.adlnet.org/xsd/adlcp_rootv1p2">
  <metadata><schema>ADL SCORM</schema><schemaversion>1.2</schemaversion></metadata>
  <organizations default="org1">
    <organization identifier="org1"><title>Quiz 1.2</title>
      <item identifier="i1" identifierref="r1"><title>Only SCO</title>
        <adlcp:masteryscore>80</adlcp:masteryscore>
        <adlcp:datafromlms>mode=test</adlcp:datafromlms>
      </item>
    </organization>
  </organizations>
  <resources>
    <resource identifier="r1" type="webcontent" adlcp:scormtype="sco" href="index.html"><file href="index.html"/></resource>
  </resources>
</manifest>"""

MANIFEST_2004 = """<?xml version="1.0"?>
<manifest identifier="m2004" xmlns="http://www.imsglobal.org/xsd/imscp_v1p1"
  xmlns:adlcp="http://www.adlnet.org/xsd/adlcp_v1p3">
  <metadata><schema>ADL SCORM</schema><schemaversion>2004 4th Edition</schemaversion></metadata>
  <organizations default="hidden_default">
    <organization identifier="other"><title>Wrong org</title>
      <item identifier="x" identifierref="ra"><title>Should not appear</title></item>
    </organization>
    <organization identifier="hidden_default"><title>Two SCOs</title>
      <item identifier="part1" identifierref="ra" parameters="?page=1"><title>Part 1</title></item>
      <item identifier="part2" identifierref="rb"><title>Part 2</title></item>
      <item identifier="hidden" identifierref="rb" isvisible="false"><title>Hidden</title></item>
    </organization>
  </organizations>
  <resources xml:base="content/">
    <resource identifier="ra" type="webcontent" adlcp:scormType="sco" href="a.html"/>
    <resource identifier="rb" type="webcontent" adlcp:scormType="sco" xml:base="b/" href="b.html"/>
  </resources>
</manifest>"""


def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    return buf.getvalue()


def _make_user(email, roles):
    if not frappe.db.exists("User", email):
        frappe.get_doc({
            "doctype": "User", "email": email, "first_name": "Scorm", "last_name": email.split(".")[1].split("@")[0],
            "send_welcome_email": 0, "roles": [{"role": r} for r in roles],
        }).insert(ignore_permissions=True)


class TestSCORMPlayer(IntegrationTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from lms.lms.api import upsert_chapter

        frappe.set_user("Administrator")
        _make_user(LEARNER, ["LMS Student"])
        _make_user(OUTSIDER, ["LMS Student"])
        if not frappe.db.exists("LMS Category", "SCORM Tests"):
            frappe.get_doc({"doctype": "LMS Category", "category": "SCORM Tests"}).insert(ignore_permissions=True)
        cls.course = frappe.get_doc({
            "doctype": "LMS Course", "title": f"SCORM test {frappe.generate_hash(length=6)}",
            "short_introduction": "x", "description": "x", "category": "SCORM Tests", "published": 1,
            "instructors": [{"instructor": "Administrator"}],
        }).insert(ignore_permissions=True)

        cls.files = []

        def chapter(title, files):
            f = frappe.get_doc({
                "doctype": "File", "file_name": f"{title}.zip", "is_private": 1, "content": _zip(files),
            }).insert(ignore_permissions=True)
            cls.files.append(f.get_full_path())
            return upsert_chapter(title, cls.course.name, True, {"name": f.name})

        cls.ch12 = chapter("Pkg12", {"imsmanifest.xml": MANIFEST_12, "index.html": "<html></html>"})
        cls.ch2004 = chapter("Pkg2004", {
            "imsmanifest.xml": MANIFEST_2004,
            "content/a.html": "<html></html>",
            "content/b/b.html": "<html></html>",
        })
        frappe.get_doc({"doctype": "LMS Enrollment", "course": cls.course.name, "member": LEARNER}).insert(
            ignore_permissions=True
        )

    @classmethod
    def tearDownClass(cls):
        frappe.set_user("Administrator")
        shutil.rmtree(frappe.get_site_path("private", "scorm", cls.course.name), ignore_errors=True)
        for path in cls.files:
            if os.path.exists(path):
                os.remove(path)
        super().tearDownClass()

    def tearDown(self):
        frappe.set_user("Administrator")

    def _lesson(self, chapter):
        return frappe.get_doc("Course Chapter", chapter.name).lessons[0].lesson

    def _core_status(self, chapter):
        return frappe.db.get_value(
            "LMS Course Progress", {"lesson": self._lesson(chapter), "member": LEARNER}, "status"
        )

    # ── manifest ─────────────────────────────────────────────────────────────
    def test_manifest_follows_default_org_xml_base_and_parameters(self):
        info = parse_manifest(MANIFEST_2004)
        self.assertEqual(info.version, "2004")
        self.assertEqual([i.identifier for i in info.items], ["part1", "part2"])
        self.assertEqual(info.items[0].href, "content/a.html?page=1")
        self.assertEqual(info.items[1].href, "content/b/b.html")

    def test_manifest_hidden_wrapper_still_delivers_children(self):
        # Same shape as Rustici's "Simple Remediation" sample: every SCO sits
        # inside an isvisible="false" wrapper item.
        info = parse_manifest("""<manifest xmlns="http://www.imsglobal.org/xsd/imscp_v1p1"
          xmlns:adlcp="http://www.adlnet.org/xsd/adlcp_v1p3">
          <metadata><schemaversion>2004 3rd Edition</schemaversion></metadata>
          <organizations default="o"><organization identifier="o"><title>T</title>
            <item identifier="wrap" isvisible="false"><title>Wrapper</title>
              <item identifier="play" identifierref="r"><title>Playing</title></item>
              <item identifier="quiz1" identifierref="q" parameters="?content=assessment1"><title>Quiz</title></item>
            </item>
          </organization></organizations>
          <resources>
            <resource identifier="r" adlcp:scormType="sco" href="p.html"/>
            <resource identifier="q" adlcp:scormType="sco" href="a.html"/>
          </resources></manifest>""")
        self.assertEqual([(i.identifier, i.title, i.href) for i in info.items], [
            ("play", "Playing", "p.html"),
            ("quiz1", "Quiz", "a.html?content=assessment1"),
        ])

    def test_durations(self):
        self.assertEqual(parse_duration("0000:01:30.5"), 90.5)
        self.assertEqual(parse_duration("PT1M30.5S"), 90.5)

    # ── access ───────────────────────────────────────────────────────────────
    def test_not_enrolled_cannot_launch(self):
        frappe.set_user(OUTSIDER)
        with self.assertRaises(frappe.PermissionError):
            scorm.get_launch(self.ch12.name)

    def test_instructor_preview_is_not_tracked(self):
        launch = scorm.get_launch(self.ch12.name)  # Administrator: instructor
        self.assertFalse(launch["tracked"])
        state = scorm.get_sco_state(self.ch12.name, "i1")
        self.assertIsNone(state["attempt"])
        self.assertEqual(state["cmi"]["cmi.core.lesson_mode"], "browse")

    def test_cannot_commit_to_someone_elses_attempt(self):
        frappe.set_user(LEARNER)
        attempt = scorm.get_sco_state(self.ch12.name, "i1")["attempt"]
        frappe.set_user(OUTSIDER)
        with self.assertRaises(frappe.PermissionError):
            scorm.commit(attempt, "s", {"cmi.core.lesson_status": "passed"})

    # ── SCORM 1.2 ────────────────────────────────────────────────────────────
    def test_scorm12_time_mastery_resume_and_completion(self):
        frappe.set_user(LEARNER)
        launch = scorm.get_launch(self.ch12.name)
        self.assertTrue(launch["tracked"])
        self.assertTrue(launch["items"][0]["url"].endswith("/Pkg12/index.html"))

        state = scorm.get_sco_state(self.ch12.name, "i1")
        self.assertEqual(state["cmi"]["cmi.core.entry"], "ab-initio")
        self.assertEqual(state["cmi"]["cmi.launch_data"], "mode=test")
        self.assertEqual(state["cmi"]["cmi.core.student_id"], LEARNER)
        att = state["attempt"]

        # Session 1: two commits, session_time grows; must not double count.
        scorm.commit(att, "s1", {"cmi.core.session_time": "0000:01:00", "cmi.core.lesson_status": "incomplete"})
        scorm.commit(att, "s1", {
            "cmi.core.session_time": "0000:02:00", "cmi.core.lesson_location": "page4",
            "cmi.suspend_data": "abc", "cmi.core.exit": "suspend",
        })
        doc = frappe.get_doc("LMS Plus SCORM Attempt", att)
        self.assertEqual(doc.total_time_seconds, 120)
        self.assertEqual(self._core_status(self.ch12), "Partially Complete")

        # Relaunch resumes the same attempt with the bookmark and suspend data.
        state = scorm.get_sco_state(self.ch12.name, "i1")
        self.assertEqual(state["attempt"], att)
        self.assertEqual(state["cmi"]["cmi.core.entry"], "resume")
        self.assertEqual(state["cmi"]["cmi.core.lesson_location"], "page4")
        self.assertEqual(state["cmi"]["cmi.suspend_data"], "abc")
        self.assertEqual(state["cmi"]["cmi.core.total_time"], "0000:02:00.00")

        # Session 2: score below the mastery score of 80 -> failed, not complete.
        scorm.commit(att, "s2", {"cmi.core.session_time": "0000:00:30", "cmi.core.score.raw": "60",
                                 "cmi.core.lesson_status": "completed"})
        doc.reload()
        self.assertEqual(doc.total_time_seconds, 150)
        self.assertEqual(doc.lesson_status, "failed")
        self.assertFalse(doc.is_complete)
        self.assertNotEqual(self._core_status(self.ch12), "Complete")

        # Score above mastery -> passed -> chapter's lesson complete in core LMS.
        scorm.commit(att, "s2", {"cmi.core.score.raw": "90", "cmi.core.lesson_status": "completed",
                                 "cmi.core.exit": ""}, terminate=1)
        doc.reload()
        self.assertTrue(doc.is_complete)
        self.assertEqual(doc.score_raw, 90)
        self.assertEqual(self._core_status(self.ch12), "Complete")

        # A finished attempt isn't resumed: the next launch is attempt 2.
        state = scorm.get_sco_state(self.ch12.name, "i1")
        self.assertNotEqual(state["attempt"], att)
        self.assertEqual(state["attempt_no"], 2)
        self.assertEqual(state["cmi"]["cmi.core.entry"], "ab-initio")

    # ── SCORM 2004, two SCOs ─────────────────────────────────────────────────
    def test_scorm2004_chapter_completes_only_when_every_sco_does(self):
        frappe.set_user(LEARNER)
        a1 = scorm.get_sco_state(self.ch2004.name, "part1")
        self.assertEqual(a1["cmi"]["cmi.entry"], "ab-initio")
        self.assertIn("content/a.html?page=1", a1["url"])
        scorm.commit(a1["attempt"], "s", {"cmi.completion_status": "completed", "cmi.success_status": "unknown",
                                          "cmi.score.scaled": "0.9", "cmi.session_time": "PT2M"})
        self.assertNotEqual(self._core_status(self.ch2004), "Complete")

        a2 = scorm.get_sco_state(self.ch2004.name, "part2")
        scorm.commit(a2["attempt"], "s", {"cmi.completion_status": "completed", "cmi.success_status": "failed"})
        self.assertNotEqual(self._core_status(self.ch2004), "Complete")  # failed doesn't count

        scorm.commit(a2["attempt"], "s", {"cmi.success_status": "passed"})
        self.assertEqual(self._core_status(self.ch2004), "Complete")

        statuses = {i["identifier"]: i["is_complete"] for i in scorm.get_launch(self.ch2004.name)["items"]}
        self.assertEqual(statuses, {"part1": True, "part2": True})

    # ── report scoping ───────────────────────────────────────────────────────
    def test_report_is_admin_only_for_learners(self):
        frappe.set_user(LEARNER)
        with self.assertRaises(frappe.PermissionError):
            scorm.scorm_report(course=self.course.name)
