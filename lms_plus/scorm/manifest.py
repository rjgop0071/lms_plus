"""
Parse a SCORM package's imsmanifest.xml into the list of launchable items.

Core LMS only takes the first <resource adlcp:scormtype="sco"> it finds, so
packages with several SCOs, xml:base, launch parameters or a non-default
organization play the wrong file (or nothing). This parser follows the
manifest structure the way the SCORM spec describes it:

    manifest -> organizations[@default] -> item tree -> identifierref
             -> resource (href + xml:base + item parameters)

Parsing uses the stdlib expat parser, which never fetches external entities
or DTDs. Launch paths that leave the package ("..", absolute URLs) are
rejected.
"""

from __future__ import annotations

import posixpath
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field


class ManifestError(Exception):
    pass


@dataclass
class LaunchItem:
    identifier: str
    title: str
    href: str  # package-relative launch path incl. parameters, e.g. "sco1/index.html?x=1"
    scorm_type: str  # "sco" or "asset"
    depth: int = 0
    mastery_score: float | None = None  # SCORM 1.2 adlcp:masteryscore
    launch_data: str = ""  # adlcp:datafromlms / adlcp:dataFromLMS
    max_time_allowed: str = ""
    time_limit_action: str = ""
    completion_threshold: str = ""  # SCORM 2004 adlcp:completionThreshold


@dataclass
class PackageInfo:
    version: str  # "1.2" or "2004"
    schema_version: str
    title: str
    items: list[LaunchItem] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def _local(tag: str) -> str:
    """Strip the XML namespace: '{ns}item' -> 'item'."""
    return tag.rsplit("}", 1)[-1]


def _attr(el: ET.Element, name: str) -> str:
    """Namespace-insensitive, case-insensitive attribute lookup (scormtype vs scormType)."""
    name = name.lower()
    for key, value in el.attrib.items():
        if _local(key).lower() == name:
            return value
    return ""


def _children(el: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in el if _local(c.tag) == name]


def _child_text(el: ET.Element, name: str) -> str:
    for c in el:
        if _local(c.tag).lower() == name.lower():
            return (c.text or "").strip()
    return ""


def _xml_base(el: ET.Element) -> str:
    for key, value in el.attrib.items():
        if key in ("{http://www.w3.org/XML/1998/namespace}base", "xml:base"):
            return value
    return ""


def _join(*parts: str) -> str:
    """Join xml:base / href segments; an absolute segment restarts the path."""
    out = ""
    for p in parts:
        if not p:
            continue
        if p.startswith("/") or "://" in p or not out:
            out = p
        else:
            out = posixpath.join(out, p)
    return out


def _detect_version(root: ET.Element) -> tuple[str, str]:
    schema_version = ""
    for md in _children(root, "metadata"):
        schema_version = _child_text(md, "schemaversion")
    sv = schema_version.lower()
    if "2004" in sv or sv.startswith("cam 1.3"):
        return "2004", schema_version
    if "1.2" in sv:
        return "1.2", schema_version
    # No/unknown schemaversion: decide from namespaces actually used.
    ns_blob = " ".join(
        [root.tag]
        + [k for el in root.iter() for k in el.attrib]
        + [el.tag for el in root.iter()]
    ).lower()
    if "adlcp_v1p3" in ns_blob or "imsss" in ns_blob or "adlseq" in ns_blob:
        return "2004", schema_version
    return "1.2", schema_version


def parse_manifest(xml_text: str | bytes) -> PackageInfo:
    try:
        # The stdlib parser does not fetch external entities or DTDs.
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise ManifestError(f"imsmanifest.xml is not valid XML: {e}") from e

    if _local(root.tag) != "manifest":
        raise ManifestError("imsmanifest.xml has no <manifest> root element")

    version, schema_version = _detect_version(root)

    # Resources by identifier, with their effective base path.
    manifest_base = _xml_base(root)
    resources: dict[str, tuple[ET.Element, str]] = {}
    for res_group in _children(root, "resources"):
        group_base = _join(manifest_base, _xml_base(res_group))
        for res in _children(res_group, "resource"):
            rid = _attr(res, "identifier")
            if rid:
                resources[rid] = (res, _join(group_base, _xml_base(res)))

    orgs_el = next(iter(_children(root, "organizations")), None)
    org = None
    if orgs_el is not None:
        orgs = _children(orgs_el, "organization")
        default_id = _attr(orgs_el, "default")
        org = next((o for o in orgs if _attr(o, "identifier") == default_id), None) or (orgs[0] if orgs else None)

    info = PackageInfo(
        version=version,
        schema_version=schema_version,
        title=(_child_text(org, "title") if org is not None else "") or "",
    )

    def add_item(item_el: ET.Element, depth: int):
        # isvisible="false" hides the item itself from the menu, but its children
        # are still delivered (packages often wrap every SCO in a hidden item).
        # A hidden leaf can only be reached through sequencing, so it isn't listed.
        hidden = _attr(item_el, "isvisible").lower() == "false"
        ref = _attr(item_el, "identifierref")
        if ref and ref in resources and not hidden:
            res, base = resources[ref]
            href = _attr(res, "href")
            if href:
                launch = _join(base, href)
                # Spec: drop a leading '?' / '&' from the item's parameters, then append.
                params = _attr(item_el, "parameters").lstrip("?&")
                if params:
                    launch += ("&" if "?" in launch else "?") + params
                mastery = _child_text(item_el, "masteryscore")
                info.items.append(
                    LaunchItem(
                        identifier=_attr(item_el, "identifier") or ref,
                        title=_child_text(item_el, "title") or ref,
                        href=launch,
                        scorm_type=(_attr(res, "scormtype") or "asset").lower(),
                        depth=depth,
                        mastery_score=float(mastery) if _is_number(mastery) else None,
                        launch_data=_child_text(item_el, "datafromlms"),
                        max_time_allowed=_child_text(item_el, "maxtimeallowed"),
                        time_limit_action=_child_text(item_el, "timelimitaction"),
                        completion_threshold=_child_text(item_el, "completionThreshold"),
                    )
                )
        for child in _children(item_el, "item"):
            add_item(child, depth + 1)

    if org is not None:
        for item_el in _children(org, "item"):
            add_item(item_el, 0)

    if not info.items:
        # Some packages ship no organization: fall back to every SCO resource.
        for rid, (res, base) in resources.items():
            if (_attr(res, "scormtype") or "").lower() == "sco" and _attr(res, "href"):
                info.items.append(
                    LaunchItem(identifier=rid, title=rid, href=_join(base, _attr(res, "href")), scorm_type="sco")
                )

    for item in info.items:
        if ".." in posixpath.normpath(item.href.split("?", 1)[0]).split("/") or "://" in item.href:
            raise ManifestError(f"Launch path escapes the package: {item.href}")

    if not info.items:
        raise ManifestError("No launchable item found in imsmanifest.xml")
    return info


def _is_number(value: str) -> bool:
    try:
        float(value)
        return True
    except (TypeError, ValueError):
        return False
