"""Bounded CPU multi-view stereo in the source reconstruction's native frame."""

import ctypes
import importlib.util
import math
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from . import check_cancel

PROFILES = {
    "preview": {"side": 640, "planes": 48, "views": 3, "images": 12},
    "standard": {"side": 960, "planes": 72, "views": 4, "images": 20},
    "detail": {"side": 1440, "planes": 96, "views": 5, "images": 24},
}
MIN_DISK = 2 * 1024**3
MIN_MEMORY = 2 * 1024**3
VIEW_LIMIT = 80000


def background_priority():
    if sys.platform != "win32":
        return lambda: None
    # GetCurrentThread returns a pointer-sized pseudo-handle, including on Win64.
    kernel = ctypes.WinDLL("kernel32")
    kernel.GetCurrentThread.restype = ctypes.c_void_p
    kernel.GetThreadPriority.argtypes = [ctypes.c_void_p]
    kernel.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
    thread = kernel.GetCurrentThread()
    priority = kernel.GetThreadPriority(thread)
    if priority == 2147483647 or not kernel.SetThreadPriority(thread, -1):
        return lambda: None
    return lambda: kernel.SetThreadPriority(thread, priority)


def memory():
    if sys.platform == "win32":
        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
                (name, ctypes.c_uint64) for name in ("total", "free", "page", "page_free", "virtual", "virtual_free", "extended")]
        value = Status()
        value.length = ctypes.sizeof(value)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(value)):
            return int(value.total), int(value.free)
    elif hasattr(os, "sysconf"):
        size = os.sysconf("SC_PAGE_SIZE")
        try:
            return size * os.sysconf("SC_PHYS_PAGES"), size * os.sysconf("SC_AVPHYS_PAGES")
        except ValueError:
            pass
    return None, None


def capability(directory):
    total, free = memory()
    disk = shutil.disk_usage(directory).free
    missing = [name for name in ("cv2", "numpy", "pycolmap") if importlib.util.find_spec(name) is None]
    required = MIN_MEMORY
    reason = (
        "Dipendenze mancanti: " + ", ".join(missing) if missing else
        "Memoria disponibile non misurabile." if free is None else
        "Servono almeno 2 GiB di RAM disponibile." if free < required else
        "Servono almeno 2 GiB di spazio libero." if disk < MIN_DISK else None
    )
    return {"available": reason is None, "reason": reason, "cpuThreads": os.cpu_count(),
            "ramTotalBytes": total, "ramAvailableBytes": free, "diskAvailableBytes": disk,
            "accelerator": "CPU", "profiles": PROFILES}


@dataclass
class View:
    image: int
    k: object
    rotation: object
    translation: object
    rgb: object
    mask: object
    depth_range: tuple
    neighbors: list


def distortion(camera):
    import numpy as np

    model = camera.model.name
    parameters = camera.params
    if model in ("PINHOLE", "SIMPLE_PINHOLE"):
        return np.zeros(4)
    if model == "SIMPLE_RADIAL":
        return np.array([parameters[3], 0, 0, 0])
    if model == "RADIAL":
        return np.array([parameters[3], parameters[4], 0, 0])
    if model in ("OPENCV", "FULL_OPENCV"):
        return parameters[4:]
    raise ValueError(f"Modello ottico non supportato: {model}.")


def prepare(image, path, side, points, neighbors):
    import cv2
    import numpy as np
    from PIL import Image

    camera = image.camera
    with Image.open(path) as original:
        width, height = original.size
        if (width, height) != (camera.width, camera.height):
            raise ValueError("Le dimensioni della foto non coincidono con il modello sparso.")
        scale = min(1.0, side / max(width, height))
        target = (max(1, round(width * scale)), max(1, round(height * scale)))
        rgb = np.asarray(original.convert("RGB").resize(target, Image.Resampling.LANCZOS))
    k = camera.calibration_matrix().copy()
    k[0] *= target[0] / width
    k[1] *= target[1] / height
    coefficients = distortion(camera)
    mask = np.ones(rgb.shape[:2], dtype=np.uint8)
    if coefficients.any():
        mx, my = cv2.initUndistortRectifyMap(k, coefficients, None, k, target, cv2.CV_32FC1)
        rgb = cv2.remap(rgb, mx, my, cv2.INTER_LINEAR)
        mask = cv2.remap(mask, mx, my, cv2.INTER_NEAREST)
    pose = image.cam_from_world()
    rotation, translation = pose.rotation.matrix(), pose.translation
    z = points @ rotation[2] + translation[2]
    z = z[z > 0]
    if z.size < 8:
        raise ValueError("Profondità sparse insufficienti per impostare l'intervallo MVS.")
    low, high = np.quantile(z, [.01, .99])
    return View(int(image.image_id), k, rotation, translation, rgb, mask, (float(low * .85), float(high * 1.15)), neighbors)


def select_views(model, image_ids, image_limit, sources_limit):
    """Rank overlapping registered cameras by shared tracks and triangulation angle."""
    import numpy as np

    registered = sorted(model.reg_image_ids())
    available = set(registered)
    if image_ids and not set(image_ids) <= available:
        raise ValueError("La selezione include fotografie estranee al modello.")
    ids = list(dict.fromkeys(image_ids or registered))
    if len(ids) < 3 or (image_ids and len(ids) > image_limit):
        raise ValueError(f"Seleziona da 3 a {image_limit} foto registrate.")
    points = {}
    centers = {}
    for i in ids:
        image = model.image(i)
        centers[i] = image.projection_center()
        points[i] = {point.point3D_id for point in image.points2D if point.has_point3D()}
    # Build an inverted index instead of comparing every camera against every other one.
    by_track = {}
    for image_id, tracks in points.items():
        for track in tracks:
            by_track.setdefault(track, []).append(image_id)
    from collections import Counter

    ranking = {}
    for i in ids:
        if len(points[i]) < 8:
            ranking[i] = []
            continue
        xyz = np.asarray([model.point3D(key).xyz for key in points[i]])
        reach = np.median(np.linalg.norm(xyz - centers[i], axis=1))
        counts = Counter(j for key in points[i] for j in by_track[key] if j != i)
        scored = []
        for j, count in counts.items():
            baseline = float(np.linalg.norm(centers[i] - centers[j]) / max(reach, 1e-8))
            if count >= 8 and .015 < baseline < .9:
                scored.append((count * min(1, baseline / .12), j))
        ranking[i] = [j for _, j in sorted(scored, reverse=True)]
    if not image_ids:
        seed = max(ids, key=lambda i: sum(len(points[i] & points[j]) for j in ranking[i][:sources_limit]))
        ids = [seed, *ranking[seed]][:image_limit]
    selected = set(ids)
    valid = {i: [j for j in ranking[i] if j in selected][:sources_limit] for i in ids}
    if sum(bool(row) for row in valid.values()) < 3:
        raise ValueError("Servono almeno tre camere sovrapposte con baseline sufficiente.")
    return valid, points


def depth_map(reference, sources, planes, stop):
    """Plane sweep with calibrated homographies, patch costs and texture rejection."""
    import cv2
    import numpy as np

    ref = cv2.cvtColor(reference.rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
    h, w = ref.shape
    texture = cv2.boxFilter(ref * ref, -1, (7, 7)) - cv2.boxFilter(ref, -1, (7, 7)) ** 2
    inverse_k = np.linalg.inv(reference.k)
    relatives = []
    for view in sources:
        rot = view.rotation @ reference.rotation.T
        trans = view.translation - rot @ reference.translation
        relatives.append((cv2.cvtColor(view.rgb, cv2.COLOR_RGB2GRAY).astype(np.float32), view.mask,
                          view.k @ rot @ inverse_k, np.outer(view.k @ trans, inverse_k[2])))
    samples = np.linspace(1 / reference.depth_range[1], 1 / reference.depth_range[0], planes)
    best = np.full((h, w), 255.0, dtype=np.float32)
    runner_up = best.copy()
    index = np.zeros((h, w), np.int16)
    previous = best.copy()
    left = best.copy()
    right = best.copy()
    for position, inverse_depth in enumerate(samples):
        check_cancel(stop)
        costs = []
        for gray, mask, rotation, shift in relatives:
            matrix = rotation + inverse_depth * shift
            warped = cv2.warpPerspective(gray, matrix, (w, h), flags=cv2.WARP_INVERSE_MAP | cv2.INTER_LINEAR)
            valid = cv2.warpPerspective(mask, matrix, (w, h), flags=cv2.WARP_INVERSE_MAP | cv2.INTER_NEAREST)
            valid = cv2.erode(valid, np.ones((5, 5), np.uint8), borderType=cv2.BORDER_CONSTANT, borderValue=0)
            patch = cv2.boxFilter(cv2.absdiff(ref, warped), -1, (5, 5))
            costs.append(np.where(valid > 0, patch, 255.0))
        # Two supporting images are preferred; a single camera map can still
        # contribute if independently confirmed by the fusion stage.
        if len(costs) >= 2:
            ranked = np.partition(np.stack(costs), 1, axis=0)
            cost = (ranked[0] + ranked[1]) / 2
        else:
            cost = costs[0]
        right[index == position - 1] = cost[index == position - 1]
        better = cost < best
        left[better] = previous[better]
        right[better] = 255
        runner_up = np.where(better, best, np.minimum(runner_up, cost))
        best = np.minimum(best, cost)
        index[better] = position
        previous = cost
    delta = np.clip(.5 * (left - right) / np.maximum(left + right - 2 * best, 1e-4), -.5, .5)
    z = (1 / (samples[index] + delta * (samples[1] - samples[0]))).astype(np.float32)
    valid = (reference.mask > 0) & (texture > 14) & (best < 32) & (runner_up - best > .02) & (index > 0) & (index < planes - 1)
    return np.where(valid, z, 0).astype(np.float32)


def fuse(directory, views, stop, progress):
    """Cross-check projected depths and merge supported world points by voxel."""
    import numpy as np

    vertices, colors, support = [], [], []
    for index, (image, view) in enumerate(views.items(), 1):
        check_cancel(stop)
        z = np.load(directory / f"{image}.npy", allow_pickle=False)
        y, x = np.where(z > 0)
        if not len(x):
            continue
        xyz = (np.column_stack([x, y, np.ones(len(x))]) @ np.linalg.inv(view.k).T) * z[y, x, None]
        world = (xyz - view.translation) @ view.rotation
        verified = np.ones(len(world), dtype=np.uint8)
        for other in view.neighbors:
            if other not in views:
                continue
            check_cancel(stop)
            camera = views[other]
            depth = np.load(directory / f"{other}.npy", allow_pickle=False)
            q = world @ camera.rotation.T + camera.translation
            projected = q @ camera.k.T
            positive = q[:, 2] > 1e-6
            pixels = np.rint(projected[:, :2] / np.where(positive, projected[:, 2], 1)[:, None])
            inside = np.flatnonzero(positive & (pixels[:, 0] >= 0) & (pixels[:, 1] >= 0) &
                                    (pixels[:, 0] < depth.shape[1]) & (pixels[:, 1] < depth.shape[0]))
            u, v = pixels[inside].astype(np.int32).T
            sampled = depth[v, u]
            match = (sampled > 0) & (np.abs(sampled - q[inside, 2]) <= .022 * q[inside, 2])
            verified[inside[match]] += 1
        good = verified >= 2
        vertices.append(world[good].astype(np.float32))
        colors.append(view.rgb[y[good], x[good]])
        support.append(verified[good])
        progress("fusion", index, len(views))
    if not vertices or not sum(map(len, vertices)):
        raise ValueError("Nessuna profondità confermata da una seconda vista.")
    points, rgb, counts = np.concatenate(vertices), np.concatenate(colors), np.concatenate(support)
    step = float(np.median([view.depth_range[0] / view.k[0, 0] for view in views.values()]) * 1.35)
    grid = np.floor((points - points.min(axis=0)) / max(step, 1e-8)).astype(np.int32)
    _, first = np.unique(grid, axis=0, return_index=True)
    return points[first], rgb[first], counts[first], step


def write_ply(path, points, rgb, counts):
    import numpy as np

    dtype = [(axis, "<f4") for axis in "xyz"] + [(component, "u1") for component in ("red", "green", "blue", "views")]
    data = np.empty(len(points), dtype=dtype)
    for axis, values in zip("xyz", points.T):
        data[axis] = values
    for component, values in zip(("red", "green", "blue"), rgb.T):
        data[component] = values
    data["views"] = counts
    with Path(path).open("wb") as target:
        target.write(("ply\nformat binary_little_endian 1.0\n"
                      f"element vertex {len(points)}\nproperty float x\nproperty float y\nproperty float z\n"
                      "property uchar red\nproperty uchar green\nproperty uchar blue\nproperty uchar views\nend_header\n").encode())
        data.tofile(target)
