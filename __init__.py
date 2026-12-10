# SPDX-License-Identifier: MIT
# Copyright (c) 2026 [Your Name / GitHub Handle]
"""
TexUV Tidy - UV & texture cleanup for Blender 4.x.

A small, dependency-free add-on that takes care of the boring part of asset
prep:

1. UV map unification   - every mesh gets the same primary UV map name
                          (default "UVMap"), optionally with the extra maps
                          removed, so Unreal / Unity / bake tools stop
                          complaining about "UVChannel_1", "UVMap.001", ...
2. Texture naming       - image data-blocks used by Principled BSDF setups are
                          renamed to an Unreal-friendly scheme
                          ``T_<Material>_BC`` / ``_N`` / ``_ORM`` / ``_R`` /
                          ``_M`` / ``_E`` according to the socket they feed.
3. Missing path check   - lists images whose external file is gone (and which
                          are not packed) before you hit a pink material.
4. Unused data purge    - deletes Image / Material data-blocks with 0 users.

Everything is reported back in the 3D Viewport sidebar (N panel > TexUV Tidy)
and can be copied to the clipboard. Operators are undo-able where Blender
supports it, nothing is ever sent anywhere, and no data is written outside the
.blend file except the optional report text-block.

The module is intentionally a single file so it can be installed as a .zip and
read/edited by anyone. See README.md for installation and usage.
"""

import os
import re

import bpy

# ---------------------------------------------------------------------------
# Add-on metadata (required by Blender's "Install from Disk" workflow)
# ---------------------------------------------------------------------------

bl_info = {
    "name": "TexUV Tidy",
    "author": "TexUV Tidy Contributors",
    "version": (1, 0, 0),
    "blender": (4, 0, 0),
    "location": "3D Viewport > Sidebar (N) > TexUV Tidy",
    "description": (
        "Unify UV map names, rename textures for Unreal Engine, "
        "find missing image files and purge unused data."
    ),
    "category": "Object",
}


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Suffixes written after ``T_<Material>_`` for the socket an image feeds.
UV_ROLE_SUFFIX = {
    "BASE_COLOR": "BC",
    "NORMAL": "N",
    "ORM": "ORM",
    "ROUGHNESS": "R",
    "METALLIC": "M",
    "EMISSION": "E",
}

#: Principled BSDF input name -> logical role.  "Emission" is the 3.x name and
#: is kept so old files still resolve; 4.x uses "Emission Color".
PRINCIPLED_ROLE_BY_INPUT = {
    "Base Color": "BASE_COLOR",
    "Normal": "NORMAL",
    "Roughness": "ROUGHNESS",
    "Metallic": "METALLIC",
    "Emission Color": "EMISSION",
    "Emission": "EMISSION",
}

#: Nodes we are happy to look through when tracing a texture back to a socket
#: (colour mixes, level adjustments, and other non-destructive tweaks).
PASS_THROUGH_NODE_TYPES = {
    "MIX",
    "MIX_RGB",
    "GAMMA",
    "HUE_SAT",
    "BRIGHTCONTRAST",
    "INVERT",
    "VALTORGB",
    "MAP_RANGE",
    "COMBINE_COLOR",
    "COMBINE_RGB",
    "CURVE_RGB",
}

#: Nodes that split a packed ORM map into its channels.
CHANNEL_SPLIT_NODE_TYPES = {
    "SEPARATE_COLOR",  # Blender 4.0+
    "SEPARATE_RGB",    # Blender 4.0+
    "SEP_RGB",         # legacy "Separate RGB"
}

#: Node type of the normal-map helper.
NORMAL_MAP_NODE_TYPE = "NORMAL_MAP"

#: Image sources that actually point at a file on disk.
FILE_SOURCE_TYPES = {"FILE", "SEQUENCE", "MOVIE"}

#: "T_Wood_Planks_BC" / "T_Wood_Planks_ORM.001"
UNREAL_TEXTURE_NAME_RE = re.compile(
    r"^T_[A-Za-z0-9_]+_(?:BC|N|ORM|R|M|E)(?:\.\d{3,})?$"
)

#: Blender appends ".001" and friends to duplicated data-blocks.
BLENDER_SUFFIX_RE = re.compile(r"\.\d{3,}$")

#: Everything that is not a safe identifier character.
UNSAFE_CHARS_RE = re.compile(r"[^0-9A-Za-z_]+")

#: Runs of underscores produced by the substitution above.
MULTI_UNDERSCORE_RE = re.compile(r"_+")


# ---------------------------------------------------------------------------
# Small pure helpers (kept free of bpy state so they are easy to read/test)
# ---------------------------------------------------------------------------

def clean_identifier(name):
    """Return *name* as a compact ``Camel_Case`` identifier.

    ``"Wood Planks.001"`` -> ``"Wood_Planks"``.  Blender's numeric duplicate
    suffix is dropped, spaces/punctuation become single underscores, and the
    result never starts or ends with an underscore.
    """
    text = BLENDER_SUFFIX_RE.sub("", (name or "").strip())
    text = text.replace(".", "_")  # keep file-ish names readable: "wood.png" -> "wood_png"
    text = UNSAFE_CHARS_RE.sub("_", text)
    text = MULTI_UNDERSCORE_RE.sub("_", text).strip("_")
    return text


def clean_texture_prefix(prefix):
    """Normalise the user supplied prefix to end with exactly one underscore."""
    text = (prefix or "").strip()
    if not text:
        return "T_"
    text = MULTI_UNDERSCORE_RE.sub("_", UNSAFE_CHARS_RE.sub("_", text))
    if not text.endswith("_"):
        text += "_"
    return text


def build_texture_name(material_name, suffix, prefix="T_"):
    """Build ``T_<Material>_<Suffix>`` from a material name and role suffix."""
    base = clean_identifier(material_name) or "Material"
    return "{}{}_{}".format(clean_texture_prefix(prefix), base, suffix)


def looks_like_texture_name(name):
    """True when *name* already follows the ``T_<something>_<Suffix>`` scheme."""
    return bool(UNREAL_TEXTURE_NAME_RE.match(name or ""))


def uv_layer_is_empty(uv_layer, epsilon=1e-6):
    """True when every loop of *uv_layer* sits at the default (0, 0)."""
    data = getattr(uv_layer, "data", ())
    if len(data) == 0:
        return True
    for loop_uv in data:
        u, v = loop_uv.uv
        if abs(u) > epsilon or abs(v) > epsilon:
            return False
    return True


def uv_layers_match(first, second, epsilon=1e-6):
    """True when two UV layers hold identical coordinates (i.e. duplicates)."""
    data_a = getattr(first, "data", ())
    data_b = getattr(second, "data", ())
    if len(data_a) != len(data_b):
        return False
    for loop_a, loop_b in zip(data_a, data_b):
        if (
            abs(loop_a.uv[0] - loop_b.uv[0]) > epsilon
            or abs(loop_a.uv[1] - loop_b.uv[1]) > epsilon
        ):
            return False
    return True


def detect_image_role(node, max_depth=4):
    """Trace a TEX_IMAGE node forward through the shader graph and return a role.

    Returns one of the ``UV_ROLE_SUFFIX`` keys, or ``None`` when the image is
    not connected / only feeds something we do not name (alpha, bump masks...).
    """
    return _trace_role(node, 0, max_depth)


def _trace_role(node, depth, max_depth):
    if node is None or depth > max_depth:
        return None
    for output in getattr(node, "outputs", ()):
        for link in getattr(output, "links", ()):
            role = _role_from_link(link.to_node, link.to_socket, depth, max_depth)
            if role:
                return role
    return None


def _role_from_link(to_node, to_socket, depth, max_depth):
    if to_node is None:
        return None
    node_type = getattr(to_node, "type", "")
    if node_type == "BSDF_PRINCIPLED":
        return PRINCIPLED_ROLE_BY_INPUT.get(getattr(to_socket, "name", ""))
    if node_type == NORMAL_MAP_NODE_TYPE:
        return "NORMAL"
    if node_type in CHANNEL_SPLIT_NODE_TYPES:
        # A single image split into R/M/AO channels: by convention an ORM map.
        return "ORM"
    if node_type in PASS_THROUGH_NODE_TYPES:
        return _trace_role(to_node, depth + 1, max_depth)
    return None


def make_unique_image_name(image, desired_name):
    """Return *desired_name*, or ``desired_name.001``... if another image uses it."""
    taken = {other.name for other in bpy.data.images if other is not image}
    if desired_name not in taken:
        return desired_name
    index = 1
    while "{}.{:03d}".format(desired_name, index) in taken:
        index += 1
    return "{}.{:03d}".format(desired_name, index)


def is_missing_image_file(image):
    """Return ``(is_missing, resolved_path)`` for an unpacked external image."""
    if getattr(image, "packed_file", None) is not None:
        return False, ""
    source = getattr(image, "source", "FILE")
    if source not in FILE_SOURCE_TYPES:
        return False, ""
    filepath = getattr(image, "filepath", "") or ""
    if not filepath:
        return True, ""
    try:
        resolved = bpy.path.abspath(filepath, library=image.library)
    except TypeError:  # very old signature
        resolved = bpy.path.abspath(filepath)
    return (not os.path.exists(resolved)), resolved


# ---------------------------------------------------------------------------
# Scene-level settings (stored in the .blend so the setup travels with it)
# ---------------------------------------------------------------------------

class TEXUV_ReportLine(bpy.types.PropertyGroup):
    """One line of the last operation report."""

    text: bpy.props.StringProperty(name="Line")


class TexUVTidySettings(bpy.types.PropertyGroup):
    """All options shown in the sidebar; persisted per .blend file."""

    # --- UV ---------------------------------------------------------------
    target_uv_name: bpy.props.StringProperty(
        name="Primary UV Name",
        default="UVMap",
        description="Name every mesh's primary UV map should end up with",
    )
    affect_all_objects: bpy.props.BoolProperty(
        name="All Mesh Objects",
        default=False,
        description="Process every mesh in the scene instead of only the selected ones",
    )
    remove_extra_uvs: bpy.props.BoolProperty(
        name="Remove Extra UV Maps",
        default=True,
        description="Delete every UV map except the kept primary one",
    )
    create_missing_uvs: bpy.props.BoolProperty(
        name="Create Missing UV Map",
        default=False,
        description="Add an empty primary UV map to meshes that have none",
    )
    protect_active_uv: bpy.props.BoolProperty(
        name="Keep Active UV Map",
        default=True,
        description="Never delete the active render UV map when cleaning",
    )
    protect_last_uv: bpy.props.BoolProperty(
        name="Keep At Least One",
        default=True,
        description="Never remove a mesh's last remaining UV map",
    )

    # --- Textures ---------------------------------------------------------
    texture_prefix: bpy.props.StringProperty(
        name="Prefix",
        default="T_",
        description="Prefix for renamed images (Unreal convention: T_)",
    )
    normalize_existing: bpy.props.BoolProperty(
        name="Normalize Existing Names",
        default=True,
        description="Re-apply the scheme to images that already look like T_<name>_<Suffix> "
                    "but belong to another material",
    )
    include_all_materials: bpy.props.BoolProperty(
        name="All Materials In File",
        default=False,
        description="Rename textures of every material, not only those used by the "
                    "selected / processed objects",
    )
    dry_run: bpy.props.BoolProperty(
        name="Dry Run (Preview Only)",
        default=False,
        description="Report what would be renamed without touching any data-block",
    )

    # --- Purge ------------------------------------------------------------
    purge_images: bpy.props.BoolProperty(
        name="Images",
        default=True,
        description="Delete Image data-blocks with zero users",
    )
    purge_materials: bpy.props.BoolProperty(
        name="Materials",
        default=True,
        description="Delete Material data-blocks with zero users",
    )

    # --- Report -----------------------------------------------------------
    report_lines: bpy.props.CollectionProperty(type=TEXUV_ReportLine)
    report_index: bpy.props.IntProperty(name="Report Index", default=0)
    last_report: bpy.props.StringProperty(
        name="Last Report",
        default="",
        description="Full text of the last report (used by the Copy button)",
    )


def get_settings(context):
    """Fetch the TexUV Tidy settings from the current scene."""
    return context.scene.texuv_tidy


def set_report(settings, header, lines, max_lines=400):
    """Replace the report list and the copyable text with a new run's output."""
    settings.report_lines.clear()
    if header:
        item = settings.report_lines.add()
        item.text = header
    for line in lines[:max_lines]:
        item = settings.report_lines.add()
        item.text = line
    if len(lines) > max_lines:
        item = settings.report_lines.add()
        item.text = "... {} more line(s)".format(len(lines) - max_lines)
    settings.last_report = "\n".join(([header] if header else []) + lines[:max_lines])
    settings.report_index = 0


def collect_mesh_objects(context, all_objects):
    """Return mesh objects to work on, using a stable scene order."""
    if all_objects:
        return [obj for obj in context.scene.objects if obj.type == "MESH"]
    return [obj for obj in context.selected_objects if obj.type == "MESH"]


def collect_materials(objects, include_all):
    """Return the materials to inspect, once each, in a stable order."""
    if include_all:
        return [mat for mat in bpy.data.materials if mat is not None]
    seen = set()
    materials = []
    for obj in objects:
        for slot in getattr(obj, "material_slots", ()):
            mat = slot.material
            if mat is None:
                continue
            key = mat.as_pointer()
            if key in seen:
                continue
            seen.add(key)
            materials.append(mat)
    return materials


def require_object_mode(operator, context):
    """Mesh edits through bpy.data are only safe outside Edit Mode."""
    if getattr(context, "mode", "OBJECT") != "OBJECT":
        operator.report({"WARNING"}, "TexUV Tidy: switch to Object Mode first")
        return False
    return True


def pick_primary_uv_layer(mesh, target_name):
    """Choose the UV map that should survive unification.

    Preference order: a non-empty map already called *target_name*, then the
    non-empty render map, the non-empty active map, any other non-empty map in
    list order, and only as a last resort an empty map (target/active/first).
    Real coordinates always win over an empty map with a nicer name.
    """
    uv_layers = mesh.uv_layers
    if len(uv_layers) == 0:
        return None

    preferred = []

    def remember(layer):
        if layer is not None and layer not in preferred:
            preferred.append(layer)

    remember(uv_layers.get(target_name))
    remember(getattr(uv_layers, "active_render", None))
    remember(uv_layers.active)

    # 1) preferred layers, if they actually hold UV data
    for layer in preferred:
        if not uv_layer_is_empty(layer):
            return layer
    # 2) any other layer that holds data
    for layer in uv_layers:
        if layer not in preferred and not uv_layer_is_empty(layer):
            return layer
    # 3) nothing has data - fall back to the nicest name available
    remember(uv_layers[0])
    return preferred[0] if preferred else None


def set_active_uv_layer(mesh, layer):
    """Make *layer* the active and active-render UV map, ignoring API drift."""
    for attribute in ("active", "active_render"):
        try:
            setattr(mesh.uv_layers, attribute, layer)
        except (AttributeError, TypeError, RuntimeError):
            pass


def free_uv_name(mesh, layer, target_name, report_lines, object_name):
    """Rename *layer* to *target_name*, moving any name clash out of the way."""
    if layer.name == target_name:
        return False
    old_target = "{}_old".format(target_name)
    for other in list(mesh.uv_layers):
        if other != layer and other.name == target_name:
            other.name = old_target
            report_lines.append(
                "{}: kept extra UV map renamed to '{}'".format(object_name, old_target)
            )
    layer.name = target_name
    return True


# ---------------------------------------------------------------------------
# Operator 1 - unify primary UV map name
# ---------------------------------------------------------------------------

class TEXUV_OT_unify_uv_maps(bpy.types.Operator):
    """Give every mesh one primary UV map with the configured name"""

    bl_idname = "texuv.unify_uv_maps"
    bl_label = "Unify UV Maps"
    bl_description = (
        "Rename each mesh's primary UV map to the configured name and, "
        "optionally, delete all extra UV maps"
    )
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.scene is not None and any(
            obj.type == "MESH" for obj in context.scene.objects
        )

    def execute(self, context):
        if not require_object_mode(self, context):
            return {"CANCELLED"}

        settings = get_settings(context)
        target_name = (settings.target_uv_name or "").strip() or "UVMap"
        objects = collect_mesh_objects(context, settings.affect_all_objects)
        if not objects:
            self.report({"WARNING"}, "TexUV Tidy: no mesh objects to process")
            return {"CANCELLED"}

        lines = []
        renamed = 0
        created = 0
        removed = 0
        untouched = 0

        for obj in objects:
            mesh = obj.data
            if mesh is None:
                continue
            uv_layers = mesh.uv_layers

            if len(uv_layers) == 0:
                if settings.create_missing_uvs:
                    uv_layers.new(name=target_name)
                    created += 1
                    lines.append("{}: created empty UV map '{}'".format(obj.name, target_name))
                else:
                    untouched += 1
                    lines.append("{}: skipped - no UV map".format(obj.name))
                continue

            keeper = pick_primary_uv_layer(mesh, target_name)
            if keeper is None:
                untouched += 1
                continue

            old_name = keeper.name
            keeper_name = keeper.name

            if settings.remove_extra_uvs:
                for other_name in [layer.name for layer in uv_layers if layer.name != keeper_name]:
                    other = uv_layers.get(other_name)
                    if other is None or other.name == keeper_name:
                        continue
                    uv_layers.remove(other)
                    removed += 1
                    lines.append(
                        "{}: removed UV map '{}'".format(obj.name, other_name)
                    )
                # Re-fetch: removing collection items can invalidate old wrappers.
                keeper = uv_layers.get(keeper_name)
                if keeper is None:
                    untouched += 1
                    lines.append("{}: skipped - UV map vanished".format(obj.name))
                    continue

            if free_uv_name(mesh, keeper, target_name, lines, obj.name):
                renamed += 1
                lines.append("{}: '{}' -> '{}'".format(obj.name, old_name, target_name))
            else:
                lines.append("{}: already '{}'".format(obj.name, target_name))

            set_active_uv_layer(mesh, keeper)

        header = (
            "UV unify: {} object(s) -> '{}' ({} renamed, {} created, {} extra map(s) removed, "
            "{} skipped)".format(len(objects), target_name, renamed, created, removed, untouched)
        )
        set_report(settings, header, lines)
        self.report(
            {"INFO"},
            "TexUV Tidy: unified {} object(s) as '{}' ({} renamed, {} extra removed)".format(
                len(objects), target_name, renamed, removed
            ),
        )
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Operator 2 - remove empty / duplicate UV maps
# ---------------------------------------------------------------------------

class TEXUV_OT_remove_unused_uvs(bpy.types.Operator):
    """Delete UV maps that are empty or exact duplicates of another map"""

    bl_idname = "texuv.remove_unused_uvs"
    bl_label = "Remove Empty / Duplicate UV Maps"
    bl_description = (
        "Remove UV maps whose coordinates are still all zero, and UV maps that "
        "duplicate an earlier map on the same mesh"
    )
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.scene is not None and any(
            obj.type == "MESH" for obj in context.scene.objects
        )

    def execute(self, context):
        if not require_object_mode(self, context):
            return {"CANCELLED"}

        settings = get_settings(context)
        objects = collect_mesh_objects(context, settings.affect_all_objects)
        if not objects:
            self.report({"WARNING"}, "TexUV Tidy: no mesh objects to process")
            return {"CANCELLED"}

        lines = []
        removed_empty = 0
        removed_duplicate = 0
        kept_meshes = 0
        protected_skips = 0

        for obj in objects:
            mesh = obj.data
            if mesh is None:
                continue
            uv_layers = mesh.uv_layers
            if len(uv_layers) == 0:
                continue

            protected = getattr(uv_layers, "active_render", None) if settings.protect_active_uv else None
            protected_name = protected.name if protected is not None else None
            survivor_names = []  # names of layers we keep, used for duplicate detection
            changed = False

            for layer_name in [layer.name for layer in uv_layers]:
                layer = uv_layers.get(layer_name)
                if layer is None:
                    continue

                if layer_name == protected_name:
                    survivor_names.append(layer_name)
                    continue

                if settings.protect_last_uv and len(uv_layers) <= 1:
                    protected_skips += 1
                    break

                if uv_layer_is_empty(layer):
                    uv_layers.remove(layer)
                    removed_empty += 1
                    changed = True
                    lines.append("{}: removed empty UV map '{}'".format(obj.name, layer_name))
                    continue

                duplicate_of = None
                for survivor_name in survivor_names:
                    survivor = uv_layers.get(survivor_name)
                    if survivor is not None and uv_layers_match(layer, survivor):
                        duplicate_of = survivor_name
                        break

                if duplicate_of is not None:
                    uv_layers.remove(layer)
                    removed_duplicate += 1
                    changed = True
                    lines.append(
                        "{}: removed duplicate UV map '{}' (same as '{}')".format(
                            obj.name, layer_name, duplicate_of
                        )
                    )
                    continue

                survivor_names.append(layer_name)

            if changed:
                kept_meshes += 1
                first_survivor = uv_layers.get(survivor_names[0]) if survivor_names else None
                if first_survivor is not None:
                    set_active_uv_layer(mesh, first_survivor)

        if removed_empty == 0 and removed_duplicate == 0:
            lines.append("Nothing to clean up - every UV map holds unique, non-zero data.")

        header = "UV cleanup: {} empty and {} duplicate map(s) removed on {} mesh(es)".format(
            removed_empty, removed_duplicate, kept_meshes
        )
        if protected_skips:
            header += ", {} mesh(es) left untouched (last map protected)".format(protected_skips)
        set_report(settings, header, lines)
        self.report(
            {"INFO"},
            "TexUV Tidy: removed {} empty / {} duplicate UV map(s)".format(
                removed_empty, removed_duplicate
            ),
        )
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Operator 3 - rename textures for Unreal
# ---------------------------------------------------------------------------

class TEXUV_OT_rename_textures(bpy.types.Operator):
    """Rename images to T_<Material>_BC / _N / _ORM / _R / _M / _E"""

    bl_idname = "texuv.rename_textures"
    bl_label = "Rename Textures (Unreal)"
    bl_description = (
        "Rename image data-blocks used by Principled BSDF setups to "
        "T_<Material>_<Suffix>, based on the socket each image feeds"
    )
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.scene is not None

    def execute(self, context):
        settings = get_settings(context)
        objects = collect_mesh_objects(context, settings.affect_all_objects)
        materials = collect_materials(objects, settings.include_all_materials)

        if not materials:
            self.report({"WARNING"}, "TexUV Tidy: no materials to inspect")
            return {"CANCELLED"}

        prefix = settings.texture_prefix
        lines = []
        renamed = 0
        already_ok = 0
        skipped = 0
        per_image_target = {}  # image -> name decided in this run

        for material in materials:
            node_tree = getattr(material, "node_tree", None)
            if node_tree is None:
                lines.append("{}: no node tree - skipped".format(material.name))
                continue

            for node in node_tree.nodes:
                image = getattr(node, "image", None)
                if getattr(node, "type", "") != "TEX_IMAGE" or image is None:
                    continue

                role = detect_image_role(node)
                suffix = UV_ROLE_SUFFIX.get(role)
                if suffix is None:
                    skipped += 1
                    lines.append(
                        "{} / {}: '{}' not connected to a recognised socket - left as is".format(
                            material.name, node.name, image.name
                        )
                    )
                    continue

                desired = build_texture_name(material.name, suffix, prefix)
                current = image.name

                if current in per_image_target:
                    decided = per_image_target[current]
                    if decided != desired:
                        skipped += 1
                        lines.append(
                            "{}: '{}' already named '{}' in this run - left as is".format(
                                material.name, current, decided
                            )
                        )
                    continue

                if current == desired or current.startswith(desired + "."):
                    already_ok += 1
                    lines.append("{}: '{}' already correct".format(material.name, current))
                    per_image_target[current] = current
                    continue

                if looks_like_texture_name(current) and not settings.normalize_existing:
                    already_ok += 1
                    lines.append(
                        "{}: '{}' already has a texture name - left as is".format(
                            material.name, current
                        )
                    )
                    per_image_target[current] = current
                    continue

                if settings.dry_run:
                    renamed += 1
                    lines.append(
                        "{}: would rename '{}' -> '{}'".format(material.name, current, desired)
                    )
                    per_image_target[current] = desired
                    continue

                final_name = make_unique_image_name(image, desired)
                if final_name != desired:
                    lines.append(
                        "{}: name '{}' already taken, using '{}'".format(
                            material.name, desired, final_name
                        )
                    )
                image.name = final_name
                per_image_target[final_name] = final_name
                per_image_target[current] = final_name
                renamed += 1
                lines.append("{}: '{}' -> '{}'".format(material.name, current, final_name))

        header = "Texture naming{}: {} renamed, {} already correct, {} skipped ({} material(s))".format(
            " (dry run)" if settings.dry_run else "", renamed, already_ok, skipped, len(materials)
        )
        set_report(settings, header, lines)
        self.report(
            {"INFO"},
            "TexUV Tidy{}: {} image(s) renamed, {} already correct".format(
                " (dry run)" if settings.dry_run else "", renamed, already_ok
            ),
        )
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Operator 4 - check for missing / unpacked image files
# ---------------------------------------------------------------------------

class TEXUV_OT_check_image_paths(bpy.types.Operator):
    """List images whose file is missing on disk and which are not packed"""

    bl_idname = "texuv.check_image_paths"
    bl_label = "Check Missing Image Paths"
    bl_description = (
        "Check every external image: is it packed, does the file still exist, "
        "and is it used at all"
    )
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return context.scene is not None

    def execute(self, context):
        settings = get_settings(context)

        missing_count = 0
        no_path_count = 0
        unused_count = 0
        packed = 0
        problem_lines = []
        unused_lines = []

        for image in bpy.data.images:
            if getattr(image, "source", "FILE") not in FILE_SOURCE_TYPES:
                continue  # Generated / Viewer / Render Result

            if getattr(image, "packed_file", None) is not None:
                packed += 1
                continue

            is_missing, resolved = is_missing_image_file(image)
            if not is_missing:
                if getattr(image, "users", 0) == 0:
                    unused_count += 1
                    unused_lines.append("UNUSED  {}  (file OK: {})".format(image.name, resolved))
                continue

            if not resolved:
                no_path_count += 1
                problem_lines.append("NO PATH {}  (image has no filepath)".format(image.name))
            else:
                missing_count += 1
                problem_lines.append("MISSING {}  ->  {}".format(image.name, resolved))

        header = (
            "Image check: {} missing, {} without path, {} unused, {} packed "
            "(of {} image data-block(s))".format(
                missing_count, no_path_count, unused_count, packed, len(bpy.data.images)
            )
        )
        lines = problem_lines + unused_lines
        if not lines:
            lines = ["All non-packed images point at files that exist."]
        set_report(settings, header, lines)

        if missing_count or no_path_count:
            self.report(
                {"WARNING"},
                "TexUV Tidy: missing image files found - see the report panel",
            )
        else:
            self.report({"INFO"}, "TexUV Tidy: no missing image files")
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Operator 5 - purge unused data-blocks
# ---------------------------------------------------------------------------

class TEXUV_OT_purge_unused_data(bpy.types.Operator):
    """Delete Image and Material data-blocks that nothing uses"""

    bl_idname = "texuv.purge_unused_data"
    bl_label = "Purge Unused Data"
    bl_description = (
        "Remove Image and Material data-blocks with zero users "
        "(fake-user and Render Result / Viewer Node images are kept)"
    )
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.scene is not None

    def execute(self, context):
        settings = get_settings(context)
        lines = []
        removed_images = 0
        removed_materials = 0
        kept_fake_user = 0
        failures = 0

        if settings.purge_images:
            for image in [img for img in bpy.data.images if img.users == 0]:
                if getattr(image, "use_fake_user", False):
                    kept_fake_user += 1
                    lines.append("kept '{}' (fake user)".format(image.name))
                    continue
                if getattr(image, "source", "") == "VIEWER" or image.name in {
                    "Render Result",
                    "Viewer Node",
                }:
                    continue
                name = image.name
                try:
                    bpy.data.images.remove(image)
                    removed_images += 1
                    lines.append("removed image '{}'".format(name))
                except (RuntimeError, ReferenceError) as error:
                    failures += 1
                    lines.append("could not remove image '{}': {}".format(name, error))

        if settings.purge_materials:
            for material in [mat for mat in bpy.data.materials if mat.users == 0]:
                if getattr(material, "use_fake_user", False):
                    kept_fake_user += 1
                    lines.append("kept material '{}' (fake user)".format(material.name))
                    continue
                name = material.name
                try:
                    bpy.data.materials.remove(material)
                    removed_materials += 1
                    lines.append("removed material '{}'".format(name))
                except (RuntimeError, ReferenceError) as error:
                    failures += 1
                    lines.append("could not remove material '{}': {}".format(name, error))

        header = "Purge: {} image(s), {} material(s) removed; {} kept by fake user, {} failure(s)".format(
            removed_images, removed_materials, kept_fake_user, failures
        )
        if not lines:
            lines.append("Nothing to purge - no unused data-blocks.")
        set_report(settings, header, lines)
        self.report(
            {"INFO"},
            "TexUV Tidy: purged {} image(s) and {} material(s)".format(
                removed_images, removed_materials
            ),
        )
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Report helpers (copy / save)
# ---------------------------------------------------------------------------

class TEXUV_OT_copy_report(bpy.types.Operator):
    """Copy the last report to the clipboard"""

    bl_idname = "texuv.copy_report"
    bl_label = "Copy Report"
    bl_description = "Copy the last TexUV Tidy report to the system clipboard"
    bl_options = {"REGISTER"}

    def execute(self, context):
        settings = get_settings(context)
        if not settings.last_report:
            self.report({"WARNING"}, "TexUV Tidy: nothing to copy yet")
            return {"CANCELLED"}
        context.window_manager.clipboard = settings.last_report
        self.report({"INFO"}, "TexUV Tidy: report copied to clipboard")
        return {"FINISHED"}


class TEXUV_OT_save_report(bpy.types.Operator):
    """Store the last report in a Text data-block inside the .blend"""

    bl_idname = "texuv.save_report"
    bl_label = "Save Report To Text Block"
    bl_description = "Write the last report into TexUV_Tidy_Report.txt inside this .blend file"
    bl_options = {"REGISTER"}

    def execute(self, context):
        settings = get_settings(context)
        if not settings.last_report:
            self.report({"WARNING"}, "TexUV Tidy: nothing to save yet")
            return {"CANCELLED"}
        text = bpy.data.texts.get("TexUV_Tidy_Report.txt")
        if text is None:
            text = bpy.data.texts.new("TexUV_Tidy_Report.txt")
        text.clear()
        text.write(settings.last_report)
        self.report({"INFO"}, "TexUV Tidy: report saved to 'TexUV_Tidy_Report.txt'")
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# UI - sidebar panel
# ---------------------------------------------------------------------------

class TEXUV_UL_report(bpy.types.UIList):
    """Scrollable list of report lines."""

    bl_idname = "TEXUV_UL_report"

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=item.text or "", icon="DOT")


class TEXUV_PT_main_panel(bpy.types.Panel):
    """Main panel with the primary action buttons."""

    bl_label = "TexUV Tidy"
    bl_idname = "TEXUV_PT_main_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "TexUV Tidy"

    def draw(self, context):
        layout = self.layout
        settings = context.scene.texuv_tidy

        column = layout.column(align=True)
        column.scale_y = 1.3
        column.operator("texuv.unify_uv_maps", text="Unify UV Maps", icon="MESH_DATA")
        column.operator(
            "texuv.remove_unused_uvs", text="Remove Empty / Duplicate UVs", icon="BRUSH_DATA"
        )
        column.operator("texuv.rename_textures", text="Rename Textures (Unreal)", icon="IMAGE_DATA")
        column.operator("texuv.check_image_paths", text="Check Image Paths", icon="FILE_REFRESH")
        column.operator("texuv.purge_unused_data", text="Purge Unused Data", icon="TRASH")

        box = layout.box()
        row = box.row()
        row.label(text="Targets:", icon="OBJECT_DATA")
        row.label(
            text="All mesh objects" if settings.affect_all_objects else "Selected only"
        )


class TEXUV_PT_uv_panel(bpy.types.Panel):
    """UV map options."""

    bl_label = "UV Maps"
    bl_idname = "TEXUV_PT_uv_panel"
    bl_parent_id = "TEXUV_PT_main_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"

    def draw(self, context):
        layout = self.layout
        settings = context.scene.texuv_tidy

        column = layout.column()
        column.prop(settings, "target_uv_name")
        column.prop(settings, "affect_all_objects")
        column.prop(settings, "remove_extra_uvs")
        column.prop(settings, "create_missing_uvs")

        column = layout.column()
        column.label(text="Cleanup protection:")
        column.prop(settings, "protect_active_uv")
        column.prop(settings, "protect_last_uv")


class TEXUV_PT_texture_panel(bpy.types.Panel):
    """Texture naming options."""

    bl_label = "Texture Naming"
    bl_idname = "TEXUV_PT_texture_panel"
    bl_parent_id = "TEXUV_PT_main_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"

    def draw(self, context):
        layout = self.layout
        settings = context.scene.texuv_tidy

        column = layout.column()
        column.prop(settings, "texture_prefix")
        column.prop(settings, "normalize_existing")
        column.prop(settings, "include_all_materials")
        column.prop(settings, "dry_run")

        box = layout.box()
        box.label(text="Sockets: BC / N / ORM / R / M / E", icon="INFO")


class TEXUV_PT_purge_panel(bpy.types.Panel):
    """Purge options."""

    bl_label = "Purge"
    bl_idname = "TEXUV_PT_purge_panel"
    bl_parent_id = "TEXUV_PT_main_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"

    def draw(self, context):
        layout = self.layout
        settings = context.scene.texuv_tidy

        split = layout.split(factor=0.5)
        split.prop(settings, "purge_images")
        split.prop(settings, "purge_materials")


class TEXUV_PT_report_panel(bpy.types.Panel):
    """Last run report."""

    bl_label = "Report"
    bl_idname = "TEXUV_PT_report_panel"
    bl_parent_id = "TEXUV_PT_main_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        settings = context.scene.texuv_tidy

        if not len(settings.report_lines):
            layout.label(text="Run an operator to see its report here.", icon="INFO")
            return

        row = layout.row()
        row.template_list(
            "TEXUV_UL_report",
            "",
            settings,
            "report_lines",
            settings,
            "report_index",
            rows=8,
        )

        row = layout.row(align=True)
        row.operator("texuv.copy_report", icon="COPYDOWN")
        row.operator("texuv.save_report", icon="TEXT")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

CLASSES = (
    TEXUV_ReportLine,
    TexUVTidySettings,
    TEXUV_OT_unify_uv_maps,
    TEXUV_OT_remove_unused_uvs,
    TEXUV_OT_rename_textures,
    TEXUV_OT_check_image_paths,
    TEXUV_OT_purge_unused_data,
    TEXUV_OT_copy_report,
    TEXUV_OT_save_report,
    TEXUV_UL_report,
    TEXUV_PT_main_panel,
    TEXUV_PT_uv_panel,
    TEXUV_PT_texture_panel,
    TEXUV_PT_purge_panel,
    TEXUV_PT_report_panel,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.texuv_tidy = bpy.props.PointerProperty(type=TexUVTidySettings)


def unregister():
    if hasattr(bpy.types.Scene, "texuv_tidy"):
        del bpy.types.Scene.texuv_tidy
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
