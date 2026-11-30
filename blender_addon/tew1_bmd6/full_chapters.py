"""One-click Full-Chapter (27-model) campaign, HD cutscene & dismemberment exporter for TEW1.

Takes a single authored pl0000_ng rig in Blender, extracts all 27 vanilla Sebastian templates
directly from the game's .tangoresource archives, projects all custom surfaces onto every
chapter / cutscene / severed-limb skeleton (preserving Havok m_hair/__clt vertex counts, <=31
surfaces, and pl0007 100% hidden), and compiles one unified tew1_dyn.bin v3 covering all chapters.
"""

from collections import defaultdict
from dataclasses import replace
from pathlib import Path
import time

import bpy
import numpy as np

from . import bmd6, build, geometry
from .dismember import HEAD_ONLY_SLOTS, MAX_SAFE_SURFACES, is_havok_surface
from .tango_extract import (
    SEBASTIAN_CORE_MODELS,
    auto_detect_game_dir,
    is_valid_game_dir,
    iter_game_archives,
    read_tango_entry,
    read_tango_index,
)

HIDDEN_ONLY_MODELS = frozenset({"pl0007"})
BODY_MODELS = frozenset({"pl0006", "pl0009_ng", "pl0200_ng", "pl0300_ng", "pl0301_ng"})
HEAD_ONLY_MODELS = frozenset({"pl0001_ng", "pl0010_ng", "pl0011_ng", "pl0012_ng", "pl0016_ng", "pl0210_ng"})

FULL_MODEL_HEAD_SLOT = {
    "pl0000_ng": "m_face",
    "pl0017_ng": "m_face",
    "pl0018_ng": "m_face",
    "pl0020_ng": "m_mouth3",
    "pl0201_ng": "m_tong",
    "pl0220_ng": "m_face",
    "pl0220_m":  "m_face",
    "pl0220_l":  "m_face",
    "pl0230_ng": "m_face",
    "em5002_ng": "m_face",
}

HEAD_ONLY_SLOT = {
    "pl0001_ng": "m_face1",
    "pl0010_ng": "m_face",
    "pl0011_ng": "m_face",
    "pl0012_ng": "m_face",
    "pl0016_ng": "m_face_crush",
    "pl0210_ng": "m_tong",
}

BODY_SLOTS_BY_MODEL = {
    "pl0000_ng": ("m_shirt__nn", "m_hand_l", "m_r_shrit_arm__na", "m_pants_leg__np"),
    "pl0017_ng": ("m_shirt", "m_metal__mt", "m_boots2__bt", "m_holster__lt"),
    "pl0018_ng": ("m_shirt", "m_metal2__mt", "m_boots3__bt", "m_holster__lt"),
    "pl0020_ng": ("m_pants", "m_coat_button", "m_boots1", "m_hand_r"),
    "pl0200_ng": ("m_shirt_body", "m_hand_r1", "m_boots__bt", "m_holster__lt"),
    "pl0201_ng": ("m_shirt_body", "m_hand_r1", "m_boots__bt", "m_holster__lt"),
    "pl0220_ng": ("m_shirt__nn", "m_vest__nv", "m_boots2__bt", "m_holster__lt"),
    "pl0220_m":  ("m_vest__nv", "m_hand_r2", "m_boots__bt", "m_holster__lt"),
    "pl0220_l":  ("m_vest__nv", "m_hand_r2", "m_boots__bt", "m_holster__lt"),
    "pl0230_ng": ("m_shirt__nn", "m_vest__nv", "m_boots2__bt", "m_holster__lt"),
    "pl0300_ng": ("m_shirt__nn", "m_vest__nv", "m_boots2__bt", "m_holster__lt"),
    "pl0301_ng": ("m_vest__nv", "m_hand_l", "m_boots__bt", "m_holster__lt"),
    "pl0006":    ("m_vest", "m_hand_R", "m_boots", "m_metal3"),
    "pl0007":    ("m_vest", "m_hand_R", "m_boots", "m_metal3"),
    "pl0009_ng": ("m_vest__nv", "m_hand_l", "m_boots__bt", "m_holster__lt"),
    "em5002_ng": ("m_shirt__nn", "m_vest__nv", "m_boots2__bt", "m_holster__lt"),
}

FRAGMENTS = {
    "pl0002": ("r_forearm", "m_hand_r1", "arm"),
    "pl0003": ("l_forearm", "m_hand_l1", "arm"),
    "pl0004": ("r_shin",    "polySurface14", "leg"),
    "pl0005": ("l_shin",    "polySurface16", "leg"),
    "pl0008": ("r_hand",    "m_hand_r3", "hand"),
}

L_ARM_SLOTS = frozenset({"m_hand_l", "m_l_hand", "m_arm_l"})
R_ARM_SLOTS = frozenset({"m_r_shrit_arm__na", "m_hand_r", "m_hand_R", "m_arm_r"})
LEG_SLOTS = frozenset({"m_pants_leg__np", "m_boots2__bt", "m_boots1", "m_boots"})


def asset_rel_path(name):
    if name == "em5002_ng":
        return "generated/nextgen/characters/em/em5002/model/em5002_ng.bmd6model"
    return build.relative_asset(name)


def _hide_surface(surf):
    return replace(surf, indices=np.zeros((1, 3), dtype=">u2"))


def _is_degenerate_hidden(surf):
    if len(surf.indices) == 0:
        return True
    if len(surf.indices) == 1 and int(surf.indices[0, 0]) == int(surf.indices[0, 1]) == int(surf.indices[0, 2]):
        return True
    return False


def _load_27_stock_templates(game_dir):
    """Extract all 27 vanilla Sebastian .bmd6model templates from game .tangoresource archives in one pass."""
    target_set = set(SEBASTIAN_CORE_MODELS)
    collected = {}  # stem -> (size, archive_path, rec)
    for arc in iter_game_archives(game_dir):
        idx = read_tango_index(arc)
        for asset_name, recs in idx.items():
            low = asset_name.lower()
            if not low.endswith(".bmd6model"):
                continue
            stem = Path(low).stem
            if stem not in target_set:
                continue
            rec = max(recs, key=lambda r: r[2])
            prev = collected.get(stem)
            if prev is None or rec[2] > prev[0]:
                collected[stem] = (rec[2], arc, rec)
        if len(collected) >= len(target_set):
            break

    templates = {}
    for stem, (_sz, arc, rec) in collected.items():
        data = read_tango_entry(arc, *rec)
        if data[:4] == b"\x1a\x36MM":
            templates[stem] = bmd6.read_model(data)
    return templates


def _skeleton_transforms(source, target):
    """Compute per-bone rigid bind-space transfer matrices and bone remap indices from source to target skeleton."""
    destination = {name: i for i, name in enumerate(target.names)}
    aliases = {"r_eye": "eye_r", "l_eye": "eye_l", "eye_r": "r_eye", "eye_l": "l_eye"}
    mats = []
    mapped = []
    for i, name in enumerate(source.names):
        parent = i
        replacement = None
        while parent != 0xFFFF and replacement is None:
            key = source.names[parent]
            replacement = destination.get(key, destination.get(aliases.get(key, "")))
            parent = source.parents[parent]
        if replacement is None:
            # Fallback to root/origin/first joint if completely disjoint fragment skeleton
            replacement = destination.get("origin", destination.get("pelvis", 0))
        native = np.vstack((target.inverse[replacement], (0.0, 0.0, 0.0, 1.0)))
        imported = np.vstack((source.inverse[i], (0.0, 0.0, 0.0, 1.0)))
        mats.append(np.linalg.solve(native, imported))
        mapped.append(target.remap[replacement])
    return np.asarray(mats, dtype=np.float64), np.asarray(mapped, dtype=np.int32)


def _surface_arrays(surface):
    rows = np.frombuffer(surface.vertices, "u1").reshape(-1, 32)
    uv = np.ndarray((surface.count, 2), ">f4", buffer=surface.vertices, offset=12, strides=(32, 4))
    return surface.positions.astype(np.float64), build.normalize(rows[:, 20:23].astype(np.float64) - 127.5), uv.astype(np.float64), rows


def _source_weights(rows, skeleton):
    code = rows[:, 23]
    secondary = np.column_stack(((code >> 4) / 30.0, ((code >> 2) & 3) / 9.0, (code & 3) / 12.0))
    weights = np.column_stack((1.0 - secondary.sum(axis=1), secondary))
    mapping = np.full(256, -1, dtype=int)
    mapping[list(skeleton.remap)] = np.arange(len(skeleton.names))
    ids = mapping[rows[:, 28:32]]
    return np.maximum(ids, 0), weights


def _encoded_weights(joints, weights):
    combined = defaultdict(float)
    for joint, weight in zip(joints, weights):
        if weight > 1e-8:
            combined[int(joint)] += float(weight)
    order = sorted(combined.items(), key=lambda item: -item[1])[:4]
    if not order:
        j0 = int(joints[0])
        return (0, j0, j0, j0, j0)
    total = sum(v for _, v in order)
    secondaries = [v / total for _, v in order[1:]] + [0.0] * (4 - len(order))
    a, b, c = (round(v * factor) for v, factor in zip(secondaries, (30, 9, 12)))
    ids = [k for k, _ in order]
    return (a * 16 + b * 4 + c, *ids, *([ids[0]] * (4 - len(ids))))


def _fit_surface(src_surf, src_skel, new_name, tpl_slot, matrices, remap, continuous=True):
    points, normal, uv, rows = _surface_arrays(src_surf)
    ids, weights = _source_weights(rows, src_skel)
    matrix = np.einsum("ni,nijk->njk", weights, matrices[ids])
    moved = np.einsum("nij,nj->ni", matrix[:, :3, :3], points) + matrix[:, :3, 3]
    local = np.linalg.inv(matrix[:, :3, :3]).transpose(0, 2, 1)
    directions = build.normalize(np.einsum("nij,nj->ni", local, normal))
    wire = np.asarray([_encoded_weights(joints, w) for joints, w in zip(remap[ids], weights)], dtype="u1")
    stream, tris, _ = build.mesh_stream(moved, directions, uv, src_surf.indices, wire, continuous_tangents=continuous)
    return bmd6.Surface(new_name, src_surf.material, stream, tris, tpl_slot.flags, tpl_slot.trailer)


def _ensure_vert0_remap(surf, target_remap):
    """Ensure vertex 0 of a head/face VB has primary bone == target_remap for tew1_dyn_runtime.dll matching."""
    raw = np.frombuffer(surf.vertices, dtype=np.uint8).reshape(-1, 32).copy()
    if len(raw) == 0 or int(raw[0, 28]) == target_remap:
        return surf
    hits = np.where(raw[:, 28] == target_remap)[0]
    if len(hits) == 0:
        return surf
    j = int(hits[0])
    raw[[0, j]] = raw[[j, 0]]
    tris = surf.indices.copy()
    m0 = tris == 0
    mj = tris == j
    tris[m0] = j
    tris[mj] = 0
    return replace(surf, vertices=raw.tobytes(), indices=tris)


def _crop_surface(surface, planes):
    points, normals, uv, _ = _surface_arrays(surface)
    keys = {}
    output, directions, coordinates, triangles = [], [], [], []
    for face in surface.indices:
        polygon = list(np.eye(3))
        for origin, direction in planes:
            distance = (points[face] - origin) @ direction
            polygon = geometry.clip_polygon(polygon, np.column_stack((distance, np.zeros(3))), 0, 0.0, True)
        if len(polygon) < 3:
            continue
        vertices = []
        for weights in polygon:
            key = tuple(sorted((int(i), round(float(w), 8)) for i, w in zip(face, weights) if w > 1e-8))
            if key not in keys:
                keys[key] = len(output)
                output.append(weights @ points[face])
                directions.append(weights @ normals[face])
                coordinates.append(weights @ uv[face])
            vertices.append(keys[key])
        triangles.extend(
            (vertices[0], a, b)
            for a, b in zip(vertices[1:], vertices[2:])
            if len({vertices[0], a, b}) == 3
        )
    if not triangles:
        return None
    return (
        np.asarray(output, dtype=np.float64),
        build.normalize(np.asarray(directions, dtype=np.float64)),
        np.asarray(coordinates, dtype=np.float64),
        np.asarray(triangles, dtype=np.int32),
    )


def _build_severed_fragment(mname, target_model, master_model, live_by_cat, continuous=True):
    anchor, main_slot, category = FRAGMENTS[mname]
    src = master_model.skeleton
    dest = target_model.skeleton
    joints = src.joints
    side = anchor[0]

    if category in ("arm", "hand"):
        elbow, wrist = joints[f"{side}_forearm"], joints[f"{side}_hand"]
        forward = build.normalize(wrist - elbow)
        start = elbow if category == "arm" else wrist - 1.2 * forward
        same_side = np.array((0.0, 1.0 if side == "l" else -1.0, 0.0))
        planes = (
            (start, forward),
            (np.array((0.0, elbow[1] * 0.72, 0.0)), same_side),
            (np.array((0.0, 0.0, 35.0)), np.array((0.0, 0.0, 1.0))),
        )
        cat_key = "larm" if side == "l" else "rarm"
    else:
        knee, ankle = joints[anchor], joints[f"{side}_foot"]
        forward = build.normalize(ankle - knee)
        same_side = np.array((0.0, 1.0 if side == "l" else -1.0, 0.0))
        planes = (
            (knee - 2.0 * forward, forward),
            (np.array((0.0, 2.0 if side == "l" else -2.0, 0.0)), same_side),
        )
        cat_key = "legs"

    cand_surfs = list(live_by_cat.get(cat_key, []))
    if not cand_surfs:
        cand_surfs = list(live_by_cat.get("torso", []))

    transfer = np.linalg.solve(
        np.vstack((dest.inverse[dest.names.index(anchor)], (0.0, 0.0, 0.0, 1.0))),
        np.vstack((src.inverse[src.names.index(anchor)], (0.0, 0.0, 0.0, 1.0))),
    )
    a, b = transfer[:3, :3], transfer[:3, 3]
    a_inv = np.linalg.inv(a)

    surfs_out = [_hide_surface(s) for s in target_model.surfaces]
    free_slots = [i for i, s in enumerate(target_model.surfaces) if not is_havok_surface(s.name)]
    tpl_default = next((s for s in target_model.surfaces if s.name == main_slot), target_model.surfaces[0])
    _, remap_tbl = _skeleton_transforms(src, dest) if category == "hand" else (None, None)

    for src_surf in cand_surfs:
        selected = _crop_surface(src_surf, planes)
        if selected is None:
            continue
        pts, nrms, uv, tris = selected
        if category == "hand":
            # Nearest-vertex lookup for finger weights using KDTree
            from mathutils.kdtree import KDTree
            kd = KDTree(len(src_surf.positions))
            for idx_p, p in enumerate(src_surf.positions):
                kd.insert((float(p[0]), float(p[1]), float(p[2])), idx_p)
            kd.balance()
            src_idx = np.array([kd.find((float(p[0]), float(p[1]), float(p[2])))[1] for p in pts], dtype=np.int64)
            src_rows = np.frombuffer(src_surf.vertices, "u1").reshape(-1, 32)[src_idx]
            s_ids, mix = _source_weights(src_rows, src)
            wire = np.asarray([_encoded_weights(remap_tbl[ids], w) for ids, w in zip(s_ids, mix)], dtype="u1")
        else:
            code = int(dest.remap[dest.names.index(anchor)])
            wire = np.tile([0, code, code, code, code], (len(pts), 1)).astype("u1")

        stream, tri_out, _ = build.mesh_stream(
            pts @ a.T + b,
            build.normalize(nrms @ a_inv),
            uv,
            tris,
            wire,
            continuous_tangents=continuous,
        )
        named_idx = next((i for i in free_slots if target_model.surfaces[i].name == main_slot), None)
        t_idx = named_idx if named_idx is not None else (free_slots[0] if free_slots else None)
        if t_idx is not None:
            free_slots.remove(t_idx)
            slot_s = target_model.surfaces[t_idx]
            surfs_out[t_idx] = bmd6.Surface(slot_s.name, src_surf.material, stream, tri_out, slot_s.flags, slot_s.trailer)
        elif len(surfs_out) < MAX_SAFE_SURFACES:
            surfs_out.append(bmd6.Surface(main_slot, src_surf.material, stream, tri_out, tpl_default.flags, tpl_default.trailer))

    return bmd6.write_model(target_model, surfs_out)


def _classify_surface_role(surf_name):
    if surf_name in HEAD_ONLY_SLOTS:
        return "HEAD"
    if surf_name in L_ARM_SLOTS:
        return "larm"
    if surf_name in R_ARM_SLOTS:
        return "rarm"
    if surf_name in LEG_SLOTS:
        return "legs"
    return "torso"


def export_full_chapters(rig, overlay_root, game_dir, continuous=True, include_emissive=True):
    """Export all 27 Sebastian chapter/cutscene/dismemberment .bmd6model files + unified tew1_dyn.bin v3."""
    from . import export_model
    from .dyn_export import export_dyn_pack

    t0 = time.perf_counter()
    root = Path(overlay_root).resolve()
    base_dir = root / "base"

    # 1. Export master pl0000_ng.bmd6model using standard plugin exporter
    master_rel = asset_rel_path("pl0000_ng")
    master_path = base_dir / master_rel
    master_path.parent.mkdir(parents=True, exist_ok=True)
    export_model(master_path, rig, continuous)
    master_model = bmd6.read_model(master_path.read_bytes())
    master_skel = master_model.skeleton

    # Classify live surfaces from exported pl0000_ng (preserving render order: non-sheer first, sheer last)
    live_surfaces = []  # (cat, Surface)
    live_by_cat = defaultdict(list)
    for surf in master_model.surfaces:
        if surf.count < 3 or _is_degenerate_hidden(surf):
            continue
        cat = _classify_surface_role(surf.name)
        live_surfaces.append((cat, surf))
        live_by_cat[cat].append(surf)

    if not live_surfaces:
        raise ValueError("pl0000_ng 导出结果中没有任何有效自定义表面，无法生成全章节模型。")

    # 2. Load all 27 vanilla Sebastian templates directly from game .tangoresource archives
    templates = _load_27_stock_templates(game_dir)
    if len(templates) < 10:
        raise ValueError(f"仅从游戏目录提取到 {len(templates)} 个原版主角模板，请确认游戏目录完整。")

    built_models = ["pl0000_ng"]
    skipped_models = []

    for mname in SEBASTIAN_CORE_MODELS:
        if mname == "pl0000_ng":
            continue
        target_model = templates.get(mname)
        if target_model is None:
            skipped_models.append(mname)
            continue

        rel = asset_rel_path(mname)
        if mname in HIDDEN_ONLY_MODELS:
            out_bytes = bmd6.write_model(target_model, [_hide_surface(s) for s in target_model.surfaces])
            build.put(root, rel, out_bytes)
            built_models.append(mname)
            continue

        if mname in FRAGMENTS:
            out_bytes = _build_severed_fragment(mname, target_model, master_model, live_by_cat, continuous=continuous)
            build.put(root, rel, out_bytes)
            built_models.append(mname)
            continue

        target_skel = target_model.skeleton
        matrices, remap = _skeleton_transforms(master_skel, target_skel)
        target_head_remap = int(target_skel.remap[target_skel.names.index("head")]) if "head" in target_skel.names else 0

        surfs_out = [_hide_surface(s) for s in target_model.surfaces]
        tpl_fallback = next((s for s in target_model.surfaces if s.name == "m_face"), target_model.surfaces[0])
        free_slots = [i for i, s in enumerate(target_model.surfaces) if not is_havok_surface(s.name)]

        has_head = mname not in BODY_MODELS
        has_body = mname not in HEAD_ONLY_MODELS
        head_slot_name = HEAD_ONLY_SLOT.get(mname) or FULL_MODEL_HEAD_SLOT.get(mname, "m_face")
        body_slots = BODY_SLOTS_BY_MODEL.get(mname, ("m_shirt__nn", "m_hand_l", "m_r_shrit_arm__na", "m_pants_leg__np"))
        cat_to_slot = {
            "HEAD": head_slot_name,
            "torso": body_slots[0],
            "larm": body_slots[1],
            "rarm": body_slots[2],
            "legs": body_slots[3],
        }

        to_place = []
        for cat, src_s in live_surfaces:
            if cat == "HEAD" and not has_head:
                continue
            if cat != "HEAD" and not has_body:
                continue
            to_place.append((cat, src_s, cat_to_slot[cat]))

        for cat, src_s, slot_name in to_place:
            named_idx = next((i for i in free_slots if target_model.surfaces[i].name == slot_name), None)
            t_idx = named_idx if named_idx is not None else (free_slots[0] if free_slots else None)
            if t_idx is not None:
                free_slots.remove(t_idx)
                tpl_slot = target_model.surfaces[t_idx]
            elif len(surfs_out) < MAX_SAFE_SURFACES:
                tpl_slot = tpl_fallback
            else:
                # Never overflow TEW1's 31-surface hard cap
                break

            fitted = _fit_surface(src_s, master_skel, slot_name, tpl_slot, matrices, remap, continuous=continuous)
            if cat == "HEAD" and target_head_remap > 0:
                fitted = _ensure_vert0_remap(fitted, target_head_remap)

            if t_idx is not None:
                surfs_out[t_idx] = fitted
            else:
                surfs_out.append(fitted)

        out_bytes = bmd6.write_model(target_model, surfs_out)
        build.put(root, rel, out_bytes)
        built_models.append(mname)

    # 3. Compile ONE unified tew1_dyn.bin v3 scanning ALL 27 exported chapter/cutscene models!
    dyn_res = export_dyn_pack(rig, root, include_extra_emissive=include_emissive)
    elapsed = time.perf_counter() - t0
    return {
        "models_built": len(built_models),
        "models_skipped": skipped_models,
        "dyn": dyn_res,
        "elapsed": elapsed,
    }


class TEW1SyncExportFullChapters(bpy.types.Operator):
    bl_idname = "export_scene.tew1_sync_export_full_chapters"
    bl_label = "一键导出全章节 27 模型 + 物理表情包 (推荐)"
    bl_description = (
        "只需在 Blender 中做好 1 个 pl0000_ng 主模，一键自动从游戏提取全部 27 个章节/过场/断肢原版模板，"
        "重映射骨骼并导出全套 27 个 .bmd6model，同时编译覆盖全章节与高清过场的 tew1_dyn.bin v3！"
    )

    @classmethod
    def poll(cls, context):
        from . import active_rig
        return bool(context.mode == "OBJECT" and active_rig(context) is not None)

    def execute(self, context):
        from . import active_rig
        from .workflow import loose_root

        ws = context.scene.tew1_workspace
        state = context.scene.tew1_hair
        rig = active_rig(context)

        game_dir = bpy.path.abspath(ws.game_dir) if ws.game_dir.strip() else ""
        if not is_valid_game_dir(game_dir):
            detected = auto_detect_game_dir()
            if detected:
                ws.game_dir = detected
                game_dir = detected
        if not is_valid_game_dir(game_dir):
            self.report({"ERROR"}, "请先在「TEW Mesh > 1」点击放大镜定位游戏目录（包含 EvilWithin.exe），插件需要从中自动读取 27 个原版章节模板。")
            return {"CANCELLED"}

        try:
            root = loose_root(ws.overlay)
            res = export_full_chapters(
                rig=rig,
                overlay_root=root,
                game_dir=game_dir,
                continuous=ws.continuous_tangents,
                include_emissive=state.auto_include_emissive,
            )
        except Exception as err:
            self.report({"ERROR"}, f"全章节导出失败: {err}")
            return {"CANCELLED"}

        dyn = res["dyn"]
        self.report(
            {"INFO"},
            f"全章节同步导出完成（{res['elapsed']:.1f}s）！已生成 {res['models_built']}/27 个章节/过场/断肢模型 + "
            f"tew1_dyn.bin v{dyn['version']}（{dyn['skeletons']} 套骨架 | {dyn['chains']} 链 | "
            f"{dyn['hair_surfaces']} 物理VB | {dyn['face_surfaces']} 面部VB | {dyn['extra_emissive']} 自发光VB）",
        )
        return {"FINISHED"}


CLASSES = (TEW1SyncExportFullChapters,)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
