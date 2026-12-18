"""``validate_profile``/``lookup_uom``/``lookup_property_id`` -- local,
hub-free authoring aids for a plugin developer working with the Dynamic
Profiles JSON format (see design/developers/plugin_model.md). All three
tools exercise ``nucore`` (or, for ``lookup_property_id``,
``standard_property_ids``) directly rather than reimplementing any parsing/
lookup logic here.

See ``nucore/schemas/README.md`` for the JSON Schema equivalent of the shape
``validate_profile`` parses -- not wired in here (this tool still validates
purely via ``Profile().load_from_json(...)`` and its captured debug-log
output, below), just a reusable reference for anyone hand-authoring/vetting
a profile document outside this chat loop.

``validate_profile`` accepts either of the two shapes this codebase uses (see
``nucore/schemas/README.md``'s "Two shapes" section): the **catalog** shape
(``families: [{instances: [...]}]``) ``nucore.Profile.__parse_profile__``
actually requires, or the flat **wire** shape (``editors``/``nodedefs``/
``linkdefs`` at the top level -- what ``generate_plugin_scaffold``'s own
``profile`` argument is, and what a plugin's backend actually sends/receives
via ``polyglot.getJsonProfile()``/``updateJsonProfile()``). A wire-shaped
document is wrapped into the catalog shape (``wrap_wire_profile_as_catalog``)
before any of the checks below run -- without this, every check here (and
``Profile.__parse_profile__`` itself) silently walks an absent/empty
``families`` list and reports no errors at all, regardless of what's
actually wrong with the document. This was a real, confirmed bug: this
tool's own description tells a caller to pass either shape, but until this
wrapping existed, a wire-shaped profile with real defects validated as
``{"valid": true, "errors": []}`` every time.

``validate_profile`` also independently cross-checks several things
``nucore.profile``'s own parser doesn't:
- every editor range's ``uom`` against the real UOM table
  (``_check_uom_consistency``) -- ``nucore.profile.__build_editor__``
  already logs a debug message for a *nonexistent* uom id, but silently
  accepts an *existing* uom id paired with the wrong range shape (e.g. uom
  25/"Enum", `nucore.uom.is_enumeration_uom`'s "index into an enumerated
  list" uoms, given a ``min``/``max`` range instead of ``subset``) -- not a
  real uom/range pairing that exists in the actual table.
- every NodeDef property's ``id`` against the real hub's format constraint
  (``_check_property_id_format``) -- any non-empty string round-trips fine
  through ``nucore.profile`` locally, but the real hub requires all-caps
  letters/digits/underscore, starting with a letter, max 30 chars (see
  ``standard_property_ids.py``).
- every NodeDef property has a non-empty ``name`` (``_check_property_has_name``) --
  ``nucore.profile``'s own parser accepts a missing ``name`` silently (``pdict.get("name")``, no
  debug log at all -- see ``nucore/schemas/README.md``'s leniency-policy note), but the real
  hub's Property spec (``design/developers/legacy/plugin_model.md`` §3 /
  ``design/developers/domain_and_plugin_models.md``'s structure table) lists ``name`` with no
  '(Optional)' marker -- same required status as ``id``/``editor`` -- so without this a nameless
  property would only ever be caught once a customer actually tries to register it on a real hub.
- every NodeDef property's optional ``hide`` is a real JSON boolean
  (``_check_property_hide_is_boolean``) -- ``nucore.profile`` stores whatever it reads, but a
  string like ``"true"`` (the way a cmd's ``native`` is written) is not a boolean on the real hub.
- every NodeDef's own ``id`` against the real hub's format constraint
  (``_check_nodedef_id_format``) -- alphanumeric/underscore only, max 31
  chars; same permissive-locally/strict-on-the-real-hub gap as property
  ids above.
- no two NodeDefs in the whole document share the same ``id``
  (``_check_no_duplicate_nodedef_ids``) -- nodedef ids only need to be
  unique within one plugin's own profile, never globally, but
  ``nucore.profile`` stores whatever's there verbatim, so two nodedefs
  sharing an ``id`` round-trip fine locally even though ``poly.addNode()``
  sending that id as the node's ``nodeDefId`` would collide on the real
  hub.
- every NodeDef has a ``links`` object with ``ctl``/``rsp`` arrays, even
  when empty (``_check_links_object_present``) -- confirmed mandatory
  against a real generated profile.json; ``nucore.profile`` leaves
  ``NodeDef.links`` as ``None`` with no error or debug log when the key is
  simply absent.
- every id a NodeDef's ``links.ctl``/``links.rsp`` names actually matches a
  linkdef defined in that instance's ``linkdefs[]`` (``_check_linkdef_
  references``) -- a dangling reference round-trips fine through
  ``nucore.profile`` locally.
- no linkdef combines ``cmd: true`` with a non-empty ``parameters`` list
  (``_check_linkdef_cmd_parameters``) -- the official Dynamic Profiles docs
  (developer.isy.io/docs/API/pg/DynamicProfiles) say a ``cmd: true``
  linkdef "must not specify any parameters"; ``nucore.profile`` doesn't
  enforce this either.
- no NodeDef declares two properties sharing the same ``id``
  (``_check_no_duplicate_property_ids``) -- ``nucore.profile`` stores
  whatever's in the ``properties`` list verbatim, so two entries with the
  same ``id`` round-trip fine locally even though the real hub would only
  ever see one of them.
- every NodeDef except the Controller's own (``id == "controller"``, still
  the placeholder at this point) has exactly one property with
  ``id == "ST"`` (``_check_nodedef_has_st_property``) -- every device needs
  one property representing its status (current temperature for a
  thermostat, on/off for a relay, current level for a dimmer, ...), but
  nothing in ``nucore.profile`` requires this. The Controller nodedef is
  exempted here specifically because its own ``ST`` property is
  unconditionally injected later by ``generate_plugin_scaffold``
  (``_ensure_controller_st_property``) regardless of what's submitted, and
  the system prompt tells the model never to author it itself -- requiring
  it in this standalone check would fail a correctly-authored profile for
  following that instruction.
- every NodeDef has a non-empty ``name`` (``_check_nodedef_has_name``), accepting either ``nls``
  (legacy) or ``name`` since ``nucore.profile``'s parser does (``profile.py:341``) -- the parser
  accepts a missing one silently with no debug log, but ``handlers/workspace.py``'s resume-listing
  already depends on ``nodedefs[0].get("name")``, so a nameless nodedef degrades this tool set's
  own resume UX, not just the real hub's.
- no two editors anywhere in the document share an id, case-insensitively
  (``_check_no_duplicate_editor_ids``) -- ``nucore.profile``'s ``add_editor`` keys its
  ``editors_dict`` by the *lowercased* id but dedupes on the *raw* one, so two editors differing
  only by case don't just silently drop the second: depending on declaration order, the survivor
  can be either the first or the second one, meaning a property's editor can silently resolve to
  a completely different range/UOM than the one actually declared for it.
- every editor's own shape -- no stray top-level fields, and every range's
  ``uom`` is a JSON string (``_check_editor_shape``) -- this happened for
  real: a generated ``CNT_RUNNING`` editor had ``names`` as a sibling of
  ``ranges`` (instead of nested inside the range object alongside
  ``subset``/``uom``) and ``uom`` as a bare int, and ``validate_profile``
  returned ``{"valid": true}`` for it twice in the same session before
  ``generate_plugin_scaffold`` wrote it to disk. ``nucore.profile``'s
  parser doesn't catch either: ``Profile.__build_editor__`` reads
  ``names`` off the *range* dict only (``rng.get("names", {})``), so a
  misplaced ``names`` is silently invisible rather than an error -- the
  editor parses "successfully" with no names at all. Separately,
  ``nucore.uom.get_uom_by_id`` coerces an int ``uom`` to ``str`` before
  lookup, so a bare-int ``uom`` also round-trips fine locally even though
  it's schema-illegal (``nucore/schemas/defs/uom.schema.json`` requires a
  string).

Deliberately *not* checked: a LinkDef's ``name``. ``linkdef.schema.json`` documents it as
intentionally optional per this directory's own leniency policy (``nucore/schemas/README.md``'s
"Leniency policy" section), matching what ``nucore.profile``'s parser actually tolerates being
absent. Adding a hard check here would make ``validate_profile`` reject a profile the schema
calls legal, and this tool has no ``warnings`` channel to report a softer concern -- considered
and declined, not an oversight.

These cross-checks exist because the system prompt tells the model to call
``lookup_uom``/``lookup_property_id`` instead of guessing from memory, and
to follow the links/linkdef rules above, but that's a request the model can
silently skip (and, if asked about it afterward, confabulate a plausible-
sounding justification for) with no consequence otherwise. These checks
make the wrong answer fail mechanically instead of depending on the model
remembering -- including inside ``generate_plugin_scaffold`` itself, which
calls this same ``validate_profile`` as its own pre-write guard
(``handlers/scaffold.py``), so a scaffold can't be generated with these
problems either.
"""

from __future__ import annotations

import logging
from typing import Any

from nucore import NuCoreError, NuCoreInterface, Profile
from nucore.uom import PREDEFINED_UOMS, get_uom_by_id, is_enumeration_uom

from ..standard_property_ids import (
    MAX_PROPERTY_ID_LENGTH,
    STANDARD_PROPERTY_IDS,
    is_valid_property_id_format,
)


def wrap_wire_profile_as_catalog(wire_profile: dict) -> dict:
    """``profile`` here (and the stored ``profile.json`` ``workspace.py``
    already reads back, per its shipped Phase 3 tests) is the Dynamic
    Profiles **wire** shape -- ``editors``/``nodedefs``/``linkdefs`` as
    top-level lists, the same document ``polyglot.getJsonProfile()``
    returns. ``nucore.Profile.load_from_json`` -- and therefore
    ``validate_profile``'s own checks -- expects nucore's internal
    **catalog** shape instead (``families: [{instances: [...]}]``); passing
    the wire shape straight through would silently validate nothing at all
    (``raw.get("families", [])`` is just an empty list, no error). Wrap it
    in one synthetic family/instance -- id/name are required by
    ``Profile.__parse_profile__`` but meaningless here, so both are a fixed
    placeholder -- purely so the real structural checks (dangling editor
    references, malformed properties/commands) still run.

    Moved here (from ``handlers/scaffold.py``, which still aliases this name
    for its own call site) so ``validate_profile`` itself can wrap a
    wire-shaped document before validating -- previously only
    ``generate_plugin_scaffold``'s own internal guard did this, so a direct
    ``validate_profile`` call (the one the system prompt tells the model to
    make on a candidate document before generating) silently validated
    nothing on the realistic, wire-shaped input it actually receives.
    """
    return {
        "families": [
            {
                "id": "generated",
                "name": "generated",
                "instances": [
                    {
                        "id": "generated",
                        "name": "generated",
                        "editors": wire_profile.get("editors", []),
                        "nodedefs": wire_profile.get("nodedefs", []),
                        "linkdefs": wire_profile.get("linkdefs", []),
                    }
                ],
            }
        ]
    }


class _CaptureHandler(logging.Handler):
    """Collects the ``logger.debug(...)`` problem reports
    ``Profile.__parse_profile__`` emits for malformed input -- it reports
    problems that way instead of raising, so this is the non-invasive way to
    surface them to a tool caller without changing nucore's own parsing
    behavior."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _check_uom_consistency(raw_profile: dict[str, Any]) -> list[str]:
    """Walks every editor range in the catalog-shaped *raw_profile* and
    flags two things ``nucore.profile.__build_editor__`` doesn't:
    - a ``uom`` id that isn't in ``PREDEFINED_UOMS`` at all (that function
      only logs a debug message for this today, same severity as every
      other structural problem it reports -- repeated here as a real error
      so it can't be missed).
    - an *existing* ``uom`` id that's one of ``is_enumeration_uom``'s
      "index into an enumerated list" uoms (25/"Enum", 146/148's
      notification-id variants) paired with a ``min``/``max`` range instead
      of ``subset`` -- structurally valid per nucore's parser (which just
      builds an ``EditorMinMaxRange`` regardless), but not a real uom/range
      pairing that exists in the actual table.
    """
    errors: list[str] = []
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            for editor in instance.get("editors") or []:
                if not isinstance(editor, dict):
                    continue
                editor_id = editor.get("id") or "?"
                for rng in editor.get("ranges") or []:
                    if not isinstance(rng, dict) or "uom" not in rng:
                        continue
                    uom_id = rng["uom"]
                    uom = get_uom_by_id(uom_id)
                    if uom is None:
                        errors.append(f"editor '{editor_id}': uom '{uom_id}' is not a recognized UOM id")
                        continue
                    if is_enumeration_uom(uom_id) and "subset" not in rng:
                        errors.append(
                            f"editor '{editor_id}': uom '{uom_id}' ({uom.label}) is an index into an "
                            "enumerated list and must use a 'subset' range, not min/max"
                        )
    return errors


def _check_property_id_format(raw_profile: dict[str, Any]) -> list[str]:
    """Walks every NodeDef's ``properties`` and flags any ``id`` that
    doesn't match the real hub's own format constraint for a Property id --
    all-caps letters/digits/underscore, starting with a letter, max 30 chars
    (see ``standard_property_ids.py``). ``nucore.profile``'s parser doesn't
    check this at all (any non-empty string round-trips fine locally), so
    without this a malformed id would only ever be caught once a customer
    actually tries to register it on a real hub.
    """
    errors: list[str] = []
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            for nodedef in instance.get("nodedefs") or []:
                if not isinstance(nodedef, dict):
                    continue
                nodedef_id = nodedef.get("id") or "?"
                for prop in nodedef.get("properties") or []:
                    if not isinstance(prop, dict):
                        continue
                    property_id = prop.get("id")
                    if not isinstance(property_id, str) or not is_valid_property_id_format(property_id):
                        errors.append(
                            f"nodedef '{nodedef_id}': property id '{property_id}' must be all-caps "
                            f"letters/digits/underscore, start with a letter, and be at most "
                            f"{MAX_PROPERTY_ID_LENGTH} characters (e.g. 'ST', 'CLITEMP', 'FLOW_RATE')"
                        )
    return errors


def _check_property_has_name(raw_profile: dict[str, Any]) -> list[str]:
    """Walks every NodeDef's ``properties`` and flags any property whose
    ``name`` is missing, not a string, or empty/whitespace-only. The real
    hub's Property spec (``design/developers/legacy/plugin_model.md`` §3
    and ``design/developers/domain_and_plugin_models.md``'s structure
    table) lists ``name`` with no '(Optional)' marker -- the same required
    status as ``id``/``editor`` -- but ``nucore.profile``'s own parser
    accepts a missing ``name`` silently (``pdict.get("name")``,
    ``src/nucore/profile.py:277``, no debug log at all -- see
    ``nucore/schemas/README.md``'s leniency-policy note), so without this a
    nameless property would only ever be caught once a customer actually
    tries to register it on a real hub.
    """
    errors: list[str] = []
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            for nodedef in instance.get("nodedefs") or []:
                if not isinstance(nodedef, dict):
                    continue
                nodedef_id = nodedef.get("id") or "?"
                for prop in nodedef.get("properties") or []:
                    if not isinstance(prop, dict):
                        continue
                    property_id = prop.get("id") or "?"
                    name = prop.get("name")
                    if not isinstance(name, str) or not name.strip():
                        errors.append(
                            f"nodedef '{nodedef_id}': property '{property_id}' is missing a 'name' "
                            "-- every property must have both an id and a name"
                        )
    return errors


def _check_property_hide_is_boolean(raw_profile: dict[str, Any]) -> list[str]:
    """Flags any NodeDef property whose optional ``hide`` is present but not a
    JSON boolean. ``nucore.profile`` stores whatever it reads
    (``pdict.get("hide")``), and a cmd's ``native`` is a ``"true"``/``"false"``
    string, so a model can easily copy that style onto ``hide``.
    """
    errors: list[str] = []
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            for nodedef in instance.get("nodedefs") or []:
                if not isinstance(nodedef, dict):
                    continue
                nodedef_id = nodedef.get("id") or "?"
                for prop in nodedef.get("properties") or []:
                    if not isinstance(prop, dict) or "hide" not in prop:
                        continue
                    if not isinstance(prop["hide"], bool):
                        errors.append(
                            f"nodedef '{nodedef_id}': property '{prop.get('id') or '?'}' has "
                            f"'hide': {prop['hide']!r} -- 'hide' must be a JSON boolean "
                            "(true/false), not a string or number"
                        )
    return errors


_MAX_NODEDEF_ID_LENGTH = 31


def _is_valid_nodedef_id_format(nodedef_id: str) -> bool:
    return (
        isinstance(nodedef_id, str)
        and 1 <= len(nodedef_id) <= _MAX_NODEDEF_ID_LENGTH
        and all(c.isalnum() or c == "_" for c in nodedef_id)
    )


def _check_nodedef_id_format(raw_profile: dict[str, Any]) -> list[str]:
    """Walks every NodeDef and flags any ``id`` that doesn't match the real
    hub's own format constraint for a NodeDef id -- alphanumeric/underscore
    only, at most 31 characters. ``nucore.profile``'s parser doesn't check
    this at all (any non-empty string round-trips fine locally, per
    ``nucore/schemas/defs/id.schema.json``'s deliberately permissive
    shape), so without this an over-length or bad-charset id, authored
    directly and never caught locally, would only ever be caught once a
    customer actually tries to register it on a real hub.
    """
    errors: list[str] = []
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            for nodedef in instance.get("nodedefs") or []:
                if not isinstance(nodedef, dict):
                    continue
                nodedef_id = nodedef.get("id")
                if not isinstance(nodedef_id, str) or not _is_valid_nodedef_id_format(nodedef_id):
                    errors.append(
                        f"nodedef id '{nodedef_id}' must be alphanumeric/underscore only and at "
                        f"most {_MAX_NODEDEF_ID_LENGTH} characters (a short, meaningful name, e.g. "
                        "'thermostat' -- unique within this profile, not globally)"
                    )
    return errors


def _check_no_duplicate_nodedef_ids(raw_profile: dict[str, Any]) -> list[str]:
    """Walks every NodeDef across the whole document and flags any ``id``
    that appears more than once -- nodedef ids only need to be unique
    within one plugin's own profile, never globally (there is no hub-wide
    rewrite step computing a globally-unique id), and this is never reset
    per family/instance: a real generated profile always has exactly one
    synthetic family/instance wrapping its entire flat nodedefs list
    anyway (see ``handlers/scaffold.py``'s ``_wrap_wire_profile_as_catalog``).
    ``nucore.profile`` stores whatever's in each instance's ``nodedefs``
    list verbatim, so two nodedefs sharing an ``id`` round-trip fine
    locally even though ``poly.addNode()`` sending that id as the node's
    ``nodeDefId`` would collide on the real hub.
    """
    errors: list[str] = []
    seen: set[str] = set()
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            for nodedef in instance.get("nodedefs") or []:
                if not isinstance(nodedef, dict):
                    continue
                nodedef_id = nodedef.get("id")
                if not isinstance(nodedef_id, str):
                    continue
                if nodedef_id in seen:
                    errors.append(
                        f"nodedef id '{nodedef_id}' is declared more than once -- every nodedef "
                        "id must be unique within this profile (it no longer needs to be unique "
                        "globally)"
                    )
                seen.add(nodedef_id)
    return errors


def _check_links_object_present(raw_profile: dict[str, Any]) -> list[str]:
    """Walks every NodeDef and requires a ``links`` object with ``ctl``/
    ``rsp`` list fields, even when both are empty -- confirmed mandatory
    against a real generated profile.json. ``nucore.profile`` leaves
    ``NodeDef.links`` as ``None`` with no error or debug log at all when
    the ``links`` key is simply absent, so without this a missing/malformed
    ``links`` object would never be caught locally.
    """
    errors: list[str] = []
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            for nodedef in instance.get("nodedefs") or []:
                if not isinstance(nodedef, dict):
                    continue
                nodedef_id = nodedef.get("id") or "?"
                links = nodedef.get("links")
                if not isinstance(links, dict):
                    errors.append(
                        f"nodedef '{nodedef_id}': missing 'links' object -- every nodedef must "
                        "include {'ctl': [...], 'rsp': [...]}, even when both are empty"
                    )
                    continue
                for key in ("ctl", "rsp"):
                    if not isinstance(links.get(key), list):
                        errors.append(
                            f"nodedef '{nodedef_id}': 'links.{key}' is required and must be a list "
                            "(use [] if none)"
                        )
    return errors


def _check_linkdef_references(raw_profile: dict[str, Any]) -> list[str]:
    """Walks every NodeDef's ``links.ctl``/``links.rsp`` and flags any id
    that doesn't match a linkdef actually defined in that same instance's
    ``linkdefs[]`` -- a dangling reference round-trips fine through
    ``nucore.profile`` locally, since it just stores the raw id list as-is.
    """
    errors: list[str] = []
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            defined_ids = {
                linkdef["id"]
                for linkdef in instance.get("linkdefs") or []
                if isinstance(linkdef, dict) and isinstance(linkdef.get("id"), str)
            }
            for nodedef in instance.get("nodedefs") or []:
                if not isinstance(nodedef, dict):
                    continue
                nodedef_id = nodedef.get("id") or "?"
                links = nodedef.get("links")
                if not isinstance(links, dict):
                    continue
                for key in ("ctl", "rsp"):
                    for ref_id in links.get(key) or []:
                        if ref_id not in defined_ids:
                            errors.append(
                                f"nodedef '{nodedef_id}': links.{key} references linkdef '{ref_id}' "
                                "which is not defined in this instance's linkdefs"
                            )
    return errors


def _check_linkdef_cmd_parameters(raw_profile: dict[str, Any]) -> list[str]:
    """Flags any linkdef combining ``cmd: true`` with a non-empty
    ``parameters`` list -- the official Dynamic Profiles docs
    (developer.isy.io/docs/API/pg/DynamicProfiles) state that a
    ``cmd: true`` linkdef "must not specify any parameters" (it means any
    direct command a responder accepts can be used in the link, with no
    fixed parameter list); ``nucore.profile`` doesn't enforce this either.
    """
    errors: list[str] = []
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            for linkdef in instance.get("linkdefs") or []:
                if not isinstance(linkdef, dict):
                    continue
                if linkdef.get("cmd") and linkdef.get("parameters"):
                    linkdef_id = linkdef.get("id") or "?"
                    errors.append(f"linkdef '{linkdef_id}': cmd is true -- must not specify parameters")
    return errors


def _check_no_duplicate_property_ids(raw_profile: dict[str, Any]) -> list[str]:
    """Walks every NodeDef's ``properties`` and flags any ``id`` that
    appears more than once within the same nodedef -- ``nucore.profile``
    just stores the ``properties`` list verbatim, so two entries sharing an
    ``id`` round-trip fine locally even though the real hub would only ever
    see one of them. Applies to every nodedef, including the Controller's.
    """
    errors: list[str] = []
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            for nodedef in instance.get("nodedefs") or []:
                if not isinstance(nodedef, dict):
                    continue
                nodedef_id = nodedef.get("id") or "?"
                seen: set[str] = set()
                for prop in nodedef.get("properties") or []:
                    if not isinstance(prop, dict):
                        continue
                    property_id = prop.get("id")
                    if not isinstance(property_id, str):
                        continue
                    if property_id in seen:
                        errors.append(
                            f"nodedef '{nodedef_id}': property id '{property_id}' is declared "
                            "more than once -- every property id must be unique within a nodedef"
                        )
                    seen.add(property_id)
    return errors


def _check_nodedef_has_st_property(raw_profile: dict[str, Any]) -> list[str]:
    """Walks every NodeDef except the Controller's own (``id ==
    "controller"``, still the placeholder at this point) and requires
    exactly one property with ``id == "ST"`` -- every device needs one
    property representing its status (current temperature for a
    thermostat, on/off for a relay, current level for a dimmer, ...), but
    ``nucore.profile`` doesn't require this at all. The Controller nodedef
    is exempted here because its own ``ST`` property is unconditionally
    injected later by ``generate_plugin_scaffold``
    (``_ensure_controller_st_property``) regardless of what's submitted,
    and the system prompt tells the model never to author it itself.
    """
    errors: list[str] = []
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            for nodedef in instance.get("nodedefs") or []:
                if not isinstance(nodedef, dict):
                    continue
                nodedef_id = nodedef.get("id") or "?"
                if nodedef_id == "controller":
                    continue
                st_count = sum(
                    1
                    for prop in nodedef.get("properties") or []
                    if isinstance(prop, dict) and prop.get("id") == "ST"
                )
                if st_count == 0:
                    errors.append(
                        f"nodedef '{nodedef_id}' has no 'ST' property -- every nodedef needs one "
                        "property representing that device's status"
                    )
    return errors


def _check_nodedef_has_name(raw_profile: dict[str, Any]) -> list[str]:
    """Walks every NodeDef and flags one whose ``nls``/``name`` are both
    missing, not a string, or empty/whitespace-only. ``nucore.profile``'s
    parser (``profile.py:341``, ``ndict.get("nls") or ndict.get("name")``)
    accepts a missing name silently, with no debug log -- but
    ``handlers/workspace.py``'s resume-listing already depends on
    ``nodedefs[0].get("name")`` for a plugin's display label, so a nameless
    nodedef degrades this tool set's own resume UX, not just a hypothetical
    real-hub concern. Accepts either ``nls`` (legacy) or ``name``, matching
    the parser exactly -- checking only ``name`` would reject an otherwise
    legal profile using the legacy field.
    """
    errors: list[str] = []
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            for nodedef in instance.get("nodedefs") or []:
                if not isinstance(nodedef, dict):
                    continue
                nodedef_id = nodedef.get("id") or "?"
                name = nodedef.get("nls") or nodedef.get("name")
                if not isinstance(name, str) or not name.strip():
                    errors.append(
                        f"nodedef '{nodedef_id}' is missing a 'name' (or legacy 'nls') -- every "
                        "nodedef needs one, e.g. for this tool set's own resume listing"
                    )
    return errors


def _check_no_duplicate_editor_ids(raw_profile: dict[str, Any]) -> list[str]:
    """Walks every editor across the whole document and flags any id that
    collides, case-insensitively, with another editor's id -- anywhere,
    not just within one instance. ``nucore.profile``'s ``add_editor``
    (``profile.py``) keys its ``editors_dict`` by the *lowercased* id but
    dedupes on the *raw* one (``if edict["id"] not in editors_dict``), so
    this is order-dependent silent data loss, not just "a second editor is
    dropped": whichever editor is declared second either gets silently
    dropped (if the first declaration's raw id already matches) or
    silently *overwrites* the first (if the raw ids differ only by case),
    depending purely on declaration order -- a property referencing either
    id can silently resolve to a completely different range/UOM than the
    one actually declared for it.
    """
    errors: list[str] = []
    seen: dict[str, str] = {}
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            for editor in instance.get("editors") or []:
                if not isinstance(editor, dict):
                    continue
                editor_id = editor.get("id")
                if not isinstance(editor_id, str):
                    continue
                key = editor_id.lower()
                if key in seen and seen[key] != editor_id:
                    errors.append(
                        f"editor ids '{seen[key]}' and '{editor_id}' collide case-insensitively "
                        "-- nucore.profile keys editors by lowercased id, so one of them is "
                        "silently dropped or silently overwrites the other depending on "
                        "declaration order, not just coexisting as two distinct editors"
                    )
                elif key in seen:
                    errors.append(
                        f"editor id '{editor_id}' is declared more than once -- every editor id "
                        "must be unique within this profile"
                    )
                else:
                    seen[key] = editor_id
    return errors


def _check_editor_shape(raw_profile: dict[str, Any]) -> list[str]:
    """Walks every editor and flags two shape mistakes ``nucore.profile``'s
    parser tolerates silently rather than erroring on:
    - any top-level field on the editor other than ``id``/``ranges`` --
      most notably a ``names`` mapping placed beside ``ranges`` instead of
      nested inside each range object (where it actually belongs, alongside
      ``subset``/``uom``). ``Profile.__build_editor__``
      (``src/nucore/profile.py``) only ever reads ``names`` off the range
      dict (``rng.get("names", {})``), so a misplaced ``names`` is simply
      invisible to the parser -- the editor "successfully" parses with no
      names at all, rather than failing loudly.
    - any range whose ``uom`` is present but not a JSON string --
      ``nucore.uom.get_uom_by_id`` coerces an int to ``str`` before lookup,
      so this round-trips fine locally even though
      ``nucore/schemas/defs/uom.schema.json`` requires a string.
    """
    errors: list[str] = []
    for family in raw_profile.get("families") or []:
        if not isinstance(family, dict):
            continue
        for instance in family.get("instances") or []:
            if not isinstance(instance, dict):
                continue
            for editor in instance.get("editors") or []:
                if not isinstance(editor, dict):
                    continue
                editor_id = editor.get("id") or "?"
                extra_fields = sorted(set(editor) - {"id", "ranges"})
                if extra_fields:
                    errors.append(
                        f"editor '{editor_id}': unexpected field(s) {extra_fields} -- only 'id' "
                        "and 'ranges' belong on an editor; 'names' (and 'uom') belong inside each "
                        "entry of 'ranges', not beside it"
                    )
                for rng in editor.get("ranges") or []:
                    if not isinstance(rng, dict) or "uom" not in rng:
                        continue
                    if not isinstance(rng["uom"], str):
                        errors.append(
                            f"editor '{editor_id}': range uom {rng['uom']!r} must be a quoted "
                            f"string (e.g. \"{rng['uom']}\"), not a number"
                        )
    return errors


def _detect_profile_shape(raw_profile: dict[str, Any]) -> tuple[dict[str, Any], str] | None:
    """Returns ``(catalog_shaped_profile, shape_name)``, or ``None`` when
    *raw_profile* has neither shape's defining keys -- nothing to validate.
    ``"families"`` present (even if it turns out empty/malformed -- that's
    a validation error below, not "no shape detected") wins over wire-shape
    detection, matching ``nucore.Profile.__parse_profile__``'s own precedence
    (it only ever reads ``families``)."""
    if "families" in raw_profile:
        families = raw_profile.get("families")
        if isinstance(families, list) and families:
            return raw_profile, "catalog"
        return None
    if any(key in raw_profile for key in ("nodedefs", "editors", "linkdefs")):
        return wrap_wire_profile_as_catalog(raw_profile), "wire"
    return None


async def validate_profile(nucore_interface: NuCoreInterface, args: dict[str, Any]) -> Any:
    """*nucore_interface* is unused -- this tool never touches the hub, it
    only exercises nucore's local profile parser plus this module's own
    independent cross-checks (see module docstring)."""
    raw_profile = args.get("profile")
    if not isinstance(raw_profile, dict):
        return {"valid": False, "errors": ["'profile' must be a JSON object"]}

    detected = _detect_profile_shape(raw_profile)
    if detected is None:
        return {
            "valid": False,
            "errors": [
                "profile has neither 'families' (catalog shape) nor 'nodedefs'/'editors'/"
                "'linkdefs' (wire shape) -- nothing to validate"
            ],
        }
    catalog_profile, shape = detected

    profile_logger = logging.getLogger("nucore.profile")
    capture = _CaptureHandler()
    profile_logger.addHandler(capture)
    # nucore.profile's own logger level (or an inherited root default of
    # WARNING when the host process never called configure_logging) would
    # otherwise drop these debug() calls before they ever reach our handler
    # -- force DEBUG for the duration of this parse, then restore.
    original_level = profile_logger.level
    profile_logger.setLevel(logging.DEBUG)
    try:
        Profile().load_from_json(catalog_profile)
    except NuCoreError as exc:
        return {"valid": False, "errors": [str(exc)]}
    except Exception as exc:
        return {"valid": False, "errors": [f"unexpected error: {exc}"]}
    finally:
        profile_logger.removeHandler(capture)
        profile_logger.setLevel(original_level)

    errors = (
        capture.messages
        + _check_uom_consistency(catalog_profile)
        + _check_property_id_format(catalog_profile)
        + _check_property_has_name(catalog_profile)
        + _check_property_hide_is_boolean(catalog_profile)
        + _check_nodedef_id_format(catalog_profile)
        + _check_no_duplicate_nodedef_ids(catalog_profile)
        + _check_links_object_present(catalog_profile)
        + _check_linkdef_references(catalog_profile)
        + _check_linkdef_cmd_parameters(catalog_profile)
        + _check_no_duplicate_property_ids(catalog_profile)
        + _check_nodedef_has_st_property(catalog_profile)
        + _check_editor_shape(catalog_profile)
        + _check_nodedef_has_name(catalog_profile)
        + _check_no_duplicate_editor_ids(catalog_profile)
    )
    result: dict[str, Any] = {"valid": not errors, "errors": errors}
    if shape == "wire":
        # Additive only -- the catalog-shape path's result stays exactly
        # {"valid", "errors"} so existing exact-equality callers/tests are
        # unaffected; "wire" is the newly-handled case worth surfacing.
        result["shape"] = shape
    return result


async def lookup_uom(nucore_interface: NuCoreInterface, args: dict[str, Any]) -> Any:
    """*nucore_interface* is unused -- this tool never touches the hub."""
    keyword = (args.get("keyword") or "").strip().lower()
    if not keyword:
        return {"error": "keyword is required"}

    matches = [
        {
            "id": entry.id,
            "name": entry.name,
            "label": entry.label,
            "description": entry.description,
            "category_id": entry.category_id,
        }
        for entry in PREDEFINED_UOMS.values()
        if keyword in (entry.name or "").lower()
        or keyword in (entry.label or "").lower()
        or keyword in (entry.description or "").lower()
        or keyword in (entry.category_id or "").lower()
    ]
    return {"matches": matches}


async def lookup_property_id(nucore_interface: NuCoreInterface, args: dict[str, Any]) -> Any:
    """*nucore_interface* is unused -- this tool never touches the hub.

    Searches ``standard_property_ids.STANDARD_PROPERTY_IDS`` -- the real
    hub's own catalogue of recognized NodeDef Property ids (``ST``,
    ``CLITEMP``, ``CLIHUM``, ...). Use this before inventing a custom
    property id: a property whose meaning matches one of these should use
    the standard id, not a made-up one.
    """
    keyword = (args.get("keyword") or "").strip().lower()
    if not keyword:
        return {"error": "keyword is required"}

    matches = [
        {"id": property_id, "label": label}
        for property_id, label in STANDARD_PROPERTY_IDS.items()
        if keyword in property_id.lower() or keyword in label.lower()
    ]
    return {"matches": matches}
