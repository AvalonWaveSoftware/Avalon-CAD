"""AvalonCad's local Python model assembly and command processing.

Solid handles stay inside the compiled modeling libraries. Large vertex buffers
stay in JavaScript/WebAssembly memory, without conversion to Python lists.
"""
import math
import sys
from pyodide.ffi import to_js
import avalon_native as native

TYPES = {"box", "rounded", "cylinder", "cone", "sphere", "tube", "threadrod", "threadtube", "polygon", "mesh", "joined", "wedge", "pyramid", "prefab", "torus", "triprism", "tetrahedron", "octahedron", "decahedron", "dodecahedron", "icosahedron", "glyph"}
MAX_TOLERANCE = 100.0

def field(obj, name, default=None):
    value = getattr(obj, name, default)
    return default if value is None else value

def is_finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

def validate_tolerance(tolerance):
    if not is_finite_number(tolerance) or tolerance <= 0 or tolerance > MAX_TOLERANCE:
        raise ValueError("Invalid curve tolerance.")

def dispose_all(owned):
    for solid in owned:
        try:
            native.dispose(solid)
        except Exception:
            # Continue disposing remaining handles so one failure does not leak the rest.
            pass

def validate_objects(objects):
    if len(objects) > 100:
        raise ValueError("Maximum 100 objects per project.")
    ids = set()
    for obj in objects:
        obj_id = field(obj, "id")
        if field(obj, "type") not in TYPES or not isinstance(obj_id, str) or not (0 < len(obj_id) <= 100) or obj_id in ids:
            raise ValueError("Project contains an invalid object.")
        ids.add(obj_id)
        for key in ("position", "rotation"):
            values = field(obj, key)
            if values is None or len(values) != 3 or any(not is_finite_number(v) or abs(v) > 10000 for v in values):
                raise ValueError("Invalid object coordinates.")

def build_model(project, tolerance, individual=False):
    if field(project, "format") != "tristancad" or field(project, "version") not in (2, 3):
        raise ValueError("This is not a supported AvalonCad project.")
    validate_tolerance(tolerance)
    validate_objects(project.objects)
    native.validate_layers(project)
    owned, parts, solids, cuts, adjustments = [], [], [], [], []
    styles = native.styles() if individual else None
    def own(solid):
        owned.append(solid)
        return solid
    try:
        for obj in project.objects:
            if field(obj, "enabled", True) is False:
                continue
            solid = own(native.make_object(obj, tolerance, styles))
            if field(project, "buildPlaneEnabled", False):
                grounded = native.floor_solid(obj, solid)
                if grounded:
                    solid = own(grounded.solid)
                    adjustments.append(grounded.adjustment)
            (cuts if field(obj, "mode") == "cut" else solids).append((obj, solid))
            if individual:
                parts.append(native.part(obj, solid, styles))
        if not solids:
            model = native.empty_result(to_js(parts), styles)
            model.floorAdjustments = to_js(adjustments)
            return model
        # Keep per-object cutout exclusions and overlap filling identical to the
        # saved .tcad contract, including cutouts shared with unselected pieces.
        groups = {}
        for obj, solid in solids:
            excluded = set(field(obj, "excludedCutouts", []))
            active = [(c, s) for c, s in cuts if field(c, "layerId", "layer-1") == field(obj, "layerId", "layer-1") and c.id not in excluded]
            key = tuple(c.id for c, _ in active)
            if key not in groups:
                groups[key] = ([], [s for _, s in active])
            groups[key][0].append(solid)
        if individual:
            # WS5: the preview's merged mesh may be geometrically equal (Architect ruling); the bridge assembles it
            # incrementally from cached pieces, or returns None to use the full union below. Exports never take this path.
            merged_model = native.preview_merge(to_js([[list(g), list(c)] for g, c in groups.values()]), to_js(parts), styles)
            if merged_model is not None:
                merged_model.floorAdjustments = to_js(adjustments)
                return merged_model
        material = []
        for group_solids, group_cuts in groups.values():
            merged = own(native.union(to_js(group_solids)))
            if group_cuts:
                merged = own(merged.subtract(own(native.union(to_js(group_cuts)))))
            material.append(merged)
        result = own(native.union(to_js(material)))
        if result.status() != "NoError":
            raise ValueError("Could not build the solid: " + result.status())
        model = native.model_result(result, to_js(parts), styles)
        model.floorAdjustments = to_js(adjustments)
        return model
    finally:
        dispose_all(owned)

def evaluate_boolean(job):
    # Merge (union) only. Per-primitive cutouts subtract on their own layer.
    objects, operation = job.objects, job.operation
    tolerance = field(job, "tolerance", .03)
    validate_tolerance(tolerance)
    cutouts = field(job, "cutouts", [])
    if operation != "add":
        raise ValueError("Only Merge is supported.")
    if not len(objects) or len(objects) < 2 and not len(cutouts):
        raise ValueError("Select at least two shapes to merge.")
    validate_objects(list(objects) + list(cutouts))
    native.assert_same_layer(objects, cutouts)
    owned = []
    def own(solid):
        owned.append(solid)
        return solid
    try:
        solids = [own(native.make_object(o, tolerance, None)) for o in objects]
        cuts = own(native.union(to_js([own(native.make_object(o, tolerance, None)) for o in cutouts]))) if len(cutouts) else None
        if cuts is not None and field(job, "fillOverlaps", False):
            base = own(solids[0].subtract(cuts))
            result = own(native.union(to_js([base] + solids[1:])))
        else:
            result = own(native.union(to_js(solids)))
            if cuts is not None:
                result = own(result.subtract(cuts))
        if result.status() != "NoError":
            raise ValueError("The operation could not produce a closed solid. Check the shapes and their overlap.")
        if result.isEmpty() or not result.volume() > 0:
            raise ValueError("The selected shapes have no material remaining.")
        return native.boolean_result(result, 0, 0)
    finally:
        dispose_all(owned)

def process_job(job):
    """Return JS objects and typed buffers directly; never serialize mesh arrays."""
    try:
        kind = field(job, "type")
        if kind not in ("preview", "check", "export", "boolean", "conjoin", "place", "groundProject"):
            raise ValueError("Unsupported geometry command.")
        if kind == "place":
            result = native.place_object(job.object, job.position, field(job, "floor", False))
        elif kind == "groundProject":
            result = native.ground_project(job.project)
        elif kind == "boolean":
            result = evaluate_boolean(job)
        else:
            model = build_model(job.project, field(job, "tolerance", .15), kind == "preview")
            result = native.finish_result(model, kind, field(job, "ground", True), field(job, "format", "stl"))
        return native.response(result, field(job, "id"), kind)
    except ValueError as error:
        return native.error_response(field(job, "id"), str(error))
    except Exception:
        return native.error_response(field(job, "id"), "Geometry command failed.")

def runtime_info():
    return native.runtime_info(sys.version.split()[0])
