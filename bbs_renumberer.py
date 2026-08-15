# =========================================================================
# BBS RENUMBERER - Dynamo Python Script node
# Revit API / RevitServices
#
# WHAT IT DOES
#   1. Uses the CURRENTLY ACTIVE / OPEN view in Revit as the BBS - it must
#      be a schedule view (ViewSchedule) when you run this node. No name
#      to type or keep in sync; whatever schedule you have open and active
#      is the one that gets renumbered.
#   2. Collects elements using the SCHEDULE VIEW ITSELF as the scope, so
#      Revit applies the BBS's own filters internally - the element set
#      is guaranteed to match the actual BBS rows, not a hand-replicated
#      approximation of its filter conditions
#   3. Reads the BBS's own Sorting/Grouping setup - every field, each
#      field's Ascending/Descending direction, and its priority order -
#      and sorts the elements to match it exactly. Each sort field is
#      bound to its ACTUAL parameter via ScheduleField.ParameterId (not
#      by matching field-name text), so the order matches what Revit
#      itself sorts by even when parameter names collide.
#   4. Writes a new sequential number into a chosen parameter, starting
#      from an input value and stepping by an input increment. TWO
#      elements get the SAME number whenever they have the SAME values on
#      the BBS's own Sorting/Grouping fields - anywhere in the schedule,
#      not only when they land next to each other. This is standard bar-
#      marking convention: identical bars share one mark wherever they
#      occur. "Itemize every instance" still controls whether the printed
#      schedule shows one row per bar or one merged row per group; it no
#      longer affects what mark a bar gets.
#
# IMPORTANT LIMITATION (read this)
#   The Revit API has no public method to read the literal row order out
#   of a rendered schedule table and map each row back to its element(s)
#   - this is a known, long-standing gap (see Autodesk's own API forums).
#   So "match the physically displayed row" is achieved here the only way
#   that's actually possible via the API: by faithfully reproducing
#   Revit's own Sorting/Grouping comparison (same fields, same parameter
#   bindings, same direction, case-insensitive text compare) rather than
#   re-deriving it from field NAMES, which is where the old script could
#   silently drift from the real order.
#   One real remaining gap: if the BBS sorts/groups on a Formula or
#   Percentage (calculated) field, there is genuinely no element
#   parameter behind it to read via the API - the script detects this,
#   logs a clear warning, and ignores that field for ordering rather than
#   silently guessing. If your BBS relies on a calculated sort field to
#   tell rows apart, verify the output order manually.
#
# ENGINE
#   Works on IronPython 2 or CPython 3 Dynamo Python Script nodes.
#   If you're on Dynamo 2.x, right-click the node > "Change Script Engine"
#   and pick either one - this code doesn't use version-specific syntax.
#
# DYNAMO WIRING
#   IN[0] -> string   : parameter to renumber, e.g. "Bar Mark" or "Mark"
#   IN[1] -> integer  : starting value, e.g. 1
#   IN[2] -> integer  : increment (optional, default 1)
#   IN[3] -> string   : prefix (optional, default ""), e.g. "B" -> B1, B2...
#   IN[4] -> integer  : zero-pad width (optional, default 0 = off),
#                        e.g. 3 -> 001, 002, 003 (only works if the target
#                        parameter is a TEXT parameter, not Integer)
#   IN[5] -> string   : schedule name (OPTIONAL). Leave this unwired /
#                        empty / None to use whatever schedule view is
#                        currently ACTIVE in Revit. Supply a name to
#                        target that specific schedule instead, regardless
#                        of what's open/active - handy for a scripted
#                        batch run over several BBS's without switching
#                        views in between.
#
#   Feed IN[0..3] from Code Block or Input nodes.
# =========================================================================

import clr
clr.AddReference('RevitAPI')
clr.AddReference('RevitServices')
from RevitServices.Persistence import DocumentManager
from RevitServices.Transactions import TransactionManager
from Autodesk.Revit.DB import (
    FilteredElementCollector, ViewSchedule, StorageType, ScheduleSortOrder,
    ElementId, BuiltInParameter
)

doc = DocumentManager.Instance.CurrentDBDocument

# ---- INPUTS -------------------------------------------------------------
param_name    = IN[0]
start_value   = IN[1]
increment     = IN[2] if len(IN) > 2 and IN[2] is not None else 1
prefix        = IN[3] if len(IN) > 3 and IN[3] is not None else ""
pad_width     = IN[4] if len(IN) > 4 and IN[4] is not None else 0
schedule_name = IN[5] if len(IN) > 5 and IN[5] else None
# pad_width = 3  ->  1, 2, 3 ... become "001", "002", "003"
# pad_width = 0  ->  no padding (default, same as before)
# schedule_name left empty/None -> falls back to Revit's active view below

log = []

# ---- 1. schedule to use: named override, else whatever's active in Revit -
target_schedule = None
error_msg = None

if schedule_name:
    for s in FilteredElementCollector(doc).OfClass(ViewSchedule).ToElements():
        if s.Name == schedule_name:
            target_schedule = s
            break
    if target_schedule is None:
        error_msg = "ERROR: no schedule found named '{}'".format(schedule_name)
else:
    # UIDocument.ActiveView is whatever view/tab has focus in Revit right
    # now. It has to actually be a schedule for this script to do
    # anything useful, so check the type and fail with a clear message
    # instead of guessing.
    uidoc = DocumentManager.Instance.CurrentUIApplication.ActiveUIDocument
    active_view = uidoc.ActiveView if uidoc is not None else None
    if active_view is None:
        error_msg = "ERROR: couldn't read Revit's active view - is a document open?"
    elif not isinstance(active_view, ViewSchedule):
        error_msg = (
            "ERROR: the active view is '{}' ({}), not a schedule. Open/activate "
            "the BBS you want to renumber (or pass a schedule name into "
            "IN[5]), then run this node again.".format(
                active_view.Name, active_view.ViewType)
        )
    else:
        target_schedule = active_view

if target_schedule is None:
    OUT = error_msg
else:
    definition = target_schedule.Definition

    # ---- 2. collect exactly the elements shown in this BBS ---------------
    # Passing the schedule VIEW ITSELF as the collector's scope makes Revit
    # apply the schedule's own filters internally - the same membership
    # test the BBS uses to decide its rows.
    filtered = list(
        FilteredElementCollector(doc, target_schedule.Id)
        .WhereElementIsNotElementType()
        .ToElements()
    )

    # ---- helper: bind a ScheduleField to the REAL parameter it reads ------
    # Matching by field NAME (the old approach) can silently grab the wrong
    # parameter when two parameters share a name (very common with shared
    # rebar parameters, "Mark" vs "Type Mark", multi-category schedules).
    # ParameterId is the same binding Revit itself uses:
    #   - negative id -> BuiltInParameter
    #   - positive id -> ElementId of a real ParameterElement
    #     (project / shared parameter)
    #   - no usable id at all -> a calculated field (Formula/Percentage)
    #     with no backing element parameter - can't be read via the API
    #
    # Revit 2024 moved ElementId to a 64-bit backing value: .IntegerValue
    # was replaced by .Value. Try both so this runs on old and new API.
    def eid_value(eid):
        try:
            return eid.Value
        except AttributeError:
            return eid.IntegerValue

    def resolve_field_getter(field):
        pid = field.ParameterId
        if pid is None or pid == ElementId.InvalidElementId:
            return None
        pid_val = eid_value(pid)
        if pid_val < 0:
            try:
                bip = BuiltInParameter(pid_val)
            except Exception:
                return None
            def getter(elem, _bip=bip):
                try:
                    return elem.get_Parameter(_bip)
                except Exception:
                    return None
            return getter
        else:
            param_elem = doc.GetElement(pid)
            if param_elem is None:
                return None
            pdef = param_elem.GetDefinition()
            def getter(elem, _pdef=pdef):
                try:
                    return elem.get_Parameter(_pdef)
                except Exception:
                    return None
            return getter

    # PERFORMANCE: elem.get_Parameter(...) walks the element's parameter
    # set every time it's called - and the same (element, field) pair gets
    # asked for repeatedly across sorting and grouping. Cache the Parameter
    # object itself the first time it's looked up.
    param_cache = {}

    def get_param(elem, cache_key, getter):
        key = (elem.UniqueId, cache_key)
        cached = param_cache.get(key, "___MISS___")
        if cached == "___MISS___":
            cached = getter(elem) if getter is not None else None
            param_cache[key] = cached
        return cached

    # ---- 3. pull the BBS's own Sorting/Grouping setup --------------------
    # GetSortGroupFields() returns the fields in the exact priority order
    # set in the schedule's "Sorting/Grouping" tab, each carrying its own
    # Ascending / Descending direction. IsItemized mirrors the "Itemize
    # every instance" checkbox at the bottom of that tab.
    sort_group_fields = definition.GetSortGroupFields()
    is_itemized = definition.IsItemized

    sort_specs = []
    for sf in sort_group_fields:
        field = definition.GetField(sf.FieldId)
        field_name = field.GetName()
        getter = resolve_field_getter(field)
        if getter is None:
            log.append(
                "WARNING: sort/group field '{}' is a calculated field "
                "(Formula/Percentage) or has no readable backing "
                "parameter - the Revit API can't read its value off an "
                "element, so it is IGNORED for sorting/grouping here. If "
                "this field is what actually distinguishes rows in the "
                "BBS, verify the numbering order manually.".format(field_name)
            )
            continue
        sort_specs.append({
            "name": field_name,
            "getter": getter,
            "descending": sf.SortOrder == ScheduleSortOrder.Descending,
        })

    def sort_value(elem, spec):
        """Numeric where the field is numeric, else the schedule's own
        display string (case-normalized) - so '8' sorts before '10' like
        the BBS shows it, and text sorts the same regardless of case,
        matching Revit's own case-insensitive text sort."""
        p = get_param(elem, spec["name"], spec["getter"])
        if p is None:
            return ""
        # Revit shows "Varies" for a field when a single element (e.g. a
        # rebar set with per-bar variation) has no single value to report.
        # Check this BEFORE pulling the raw numeric value - otherwise two
        # rows that both display "Varies" get split apart by whatever
        # differing raw number sits underneath.
        val = p.AsValueString()
        if val is not None and val.strip().lower() in ("varies", "<varies>"):
            return "Varies"
        if p.StorageType == StorageType.Double:
            return p.AsDouble()
        if p.StorageType == StorageType.Integer:
            return p.AsInteger()
        return val if val is not None else (p.AsString() or "")

    def sort_rank(value):
        """Wraps a sort_value() result so numbers only ever get compared
        against numbers, and text/missing values only against each other
        (case-insensitively, matching Revit's own text sort)."""
        if isinstance(value, (int, float)):
            return (0, value, "")
        return (1, 0.0, str(value).lower())

    def group_key(elem):
        """Combined value of every sort/group field - elements sharing
        this key are the same BBS row when the schedule merges instances.
        "Varies" is just an ordinary value here: two rows only merge if
        ALL of their sort/group fields actually match, including the case
        where both happen to show "Varies" on the same field alongside
        matching values everywhere else - exactly Revit's own rule."""
        return tuple(str(sort_value(elem, spec)) for spec in sort_specs)

    # Multi-key stable sort: apply the lowest-priority field first and the
    # primary field last, each with its own direction, so the final order
    # matches the schedule's Sorting/Grouping tab exactly.
    if sort_specs:
        for spec in reversed(sort_specs):
            filtered.sort(key=lambda e, sp=spec: sort_rank(sort_value(e, sp)), reverse=spec["descending"])
    else:
        filtered.sort(key=lambda e: e.UniqueId)

    # ---- 4. renumber - SAME VALUES = SAME MARK, ANYWHERE IN THE SCHEDULE ---
    # This is standard bar-marking convention: two bars get the same mark
    # if they're identical (same values on the schedule's Sorting/Grouping
    # fields), no matter where they fall in the list - not only when they
    # happen to be neighbours after sorting. "Itemize every instance"
    # still controls whether the schedule PRINTS one row per bar or one
    # merged row per group; it no longer controls the mark itself - a
    # bar's mark is always "have I seen this exact combination before?"
    TransactionManager.Instance.EnsureInTransaction(doc)

    current = start_value
    key_to_value = {}  # first-seen key -> the mark assigned to it

    for elem in filtered:
        this_key = group_key(elem) if sort_specs else elem.UniqueId

        if this_key not in key_to_value:
            key_to_value[this_key] = current
            current += increment

        group_value = key_to_value[this_key]

        # Primary lookup by exact name. Some elements (rebar sets/systems
        # in particular) don't return a hit here even though the same-
        # named parameter is visible in the UI - e.g. trailing whitespace,
        # case differences, or the parameter only being reachable via the
        # element's parameter collection rather than LookupParameter's
        # internal name match. Fall back to a manual scan before giving up.
        p = elem.LookupParameter(param_name)
        if p is None:
            target = param_name.strip().lower()
            for cand in elem.Parameters:
                try:
                    if cand.Definition.Name.strip().lower() == target:
                        p = cand
                        break
                except Exception:
                    continue

        if p is None or p.IsReadOnly:
            reason = "missing" if p is None else "read-only"
            log.append(
                "SKIP {} - parameter '{}' is {} - this row WOULD have been "
                "numbered {}, but the value can't be written to this "
                "parameter on this element (Revit itself won't let a "
                "computed/multi-value field like this be overwritten with "
                "a single value - this is a Revit-level restriction, not "
                "something the script can bypass).".format(
                    elem.Id, param_name, reason, group_value)
            )
        elif p.StorageType == StorageType.Integer:
            # Integer parameters can't store leading zeros - Revit will
            # always display "1", never "001". Pad only works on Text.
            p.Set(group_value)
            if pad_width:
                log.append("{} -> {} (WARNING: Integer param can't show zero-padding)".format(elem.Id, group_value))
            else:
                log.append("{} -> {}".format(elem.Id, group_value))
        elif p.StorageType == StorageType.Double:
            # "Number" parameters store a raw float - Set() needs an
            # actual float here, NOT a formatted string, or the write
            # silently fails to take. Padding/prefix need a Text field.
            p.Set(float(group_value))
            if pad_width or prefix:
                log.append("{} -> {} (WARNING: Number param can't show padding/prefix)".format(elem.Id, group_value))
            else:
                log.append("{} -> {}".format(elem.Id, group_value))
        elif p.StorageType == StorageType.String:
            number_str = str(group_value).zfill(pad_width) if pad_width else str(group_value)
            new_val = "{}{}".format(prefix, number_str)
            p.Set(new_val)
            log.append("{} -> {}".format(elem.Id, new_val))
        else:
            log.append("SKIP {} - parameter '{}' has an unsupported storage type ({})".format(
                elem.Id, param_name, p.StorageType))

    TransactionManager.Instance.TransactionTaskDone()

    OUT = log
