"""Reconstruction Check configuration and local reference system."""

import importlib.metadata
import importlib.util
import math
import os

import numpy as np

MODULE_ID = "field-check.reconstruction"
VERSION = 1
BACKEND_VERSION = "4.2.1"
MAX_PHOTOS = 1500
LOCAL_REFERENCE = {"type": "sfm-local", "unit": "arbitrary", "metric": False, "crs": None}


def available():
    try:
        return (importlib.util.find_spec("pycolmap") is not None
                and importlib.metadata.version("pycolmap") == BACKEND_VERSION)
    except (ImportError, ValueError):
        return False


def configure(preset):
    settings = {
        "rapid": {"maxImageSize": 2000, "maxFeatures": 4096, "sequence": 8, "neighbors": 8, "exhaustiveUpTo": 36},
        "deep": {"maxImageSize": 3200, "maxFeatures": 8192, "sequence": 16, "neighbors": 20, "exhaustiveUpTo": 100},
    }
    if preset not in settings:
        raise ValueError("Profilo Reconstruction Check non valido.")
    return {"id": MODULE_ID, "version": VERSION, "backend": "PyCOLMAP", "backendVersion": BACKEND_VERSION,
            "preset": preset, "device": "CPU", "threads": min(2 if preset == "deep" else 6, os.cpu_count() or 1),
            **settings[preset]}


def value(photo, key):
    return (photo.get("metadata") or {}).get(key, {}).get("value")


def number(v, lower, upper):
    return type(v) in (float, int) and lower <= v <= upper


def intrinsics(photo, size, orientation, optical=None):
    width, height = size
    raw_width, raw_height = (height, width) if orientation in (5, 6, 7, 8) else size
    focal = value(photo, "calibratedFocalLengthPx")
    equivalent = value(photo, "focalLength35mmEquivalentMm")
    cx = value(photo, "calibratedOpticalCenterXPx")
    cy = value(photo, "calibratedOpticalCenterYPx")
    principal = "image-center"
    estimated = optical.get("focalPerWidth") * raw_width if optical else None
    if number(estimated, 0.1 * max(size), 10 * max(size)):
        focal = estimated
        source = optical["source"]
    elif number(focal, 0.1 * max(size), 10 * max(size)):
        source = "camera-calibration"
    elif number(equivalent, 1, 5000):
        focal = equivalent * math.hypot(*size) / math.hypot(36, 24)
        source = "exif-35mm-diagonal"
    else:
        focal = 1.2 * max(size)
        source = "size-heuristic"
    if number(cx, 0, raw_width) and number(cy, 0, raw_height) and source == "camera-calibration":
        cx, cy = {
            1: (cx, cy), 2: (raw_width - cx, cy), 3: (raw_width - cx, raw_height - cy),
            4: (cx, raw_height - cy), 5: (cy, cx), 6: (raw_height - cy, cx),
            7: (raw_height - cy, raw_width - cx), 8: (cy, raw_width - cx),
        }[orientation]
        principal = "camera-calibration"
    else:
        cx, cy = width / 2, height / 2
    return {"make": value(photo, "make"), "camera": value(photo, "cameraModel"),
            "lens": value(photo, "lensModel"), "focalMm": value(photo, "focalLengthMm"),
            "equivalentMm": equivalent, "orientation": orientation, "size": list(size),
            "model": "SIMPLE_RADIAL", "parameters": [round(focal, 6), round(cx, 6), round(cy, 6), 0],
            "focalSource": source, "principalSource": principal, "profile": optical.get("id") if optical else None}


def gps(photo):
    lon, lat = value(photo, "longitude"), value(photo, "latitude")
    if not number(lon, -180, 180) or not number(lat, -90, 90):
        return None
    heights = {}
    for key in ("gpsAltitudeM", "absoluteAltitudeM", "relativeAltitudeM"):
        field = (photo.get("metadata") or {}).get(key, {})
        if number(field.get("value"), -1500, 100000):
            heights[key] = field
    return {"longitude": lon, "latitude": lat, "heights": heights}


def ecef(lon_lat_height):
    lon, lat, height = np.asarray(lon_lat_height, dtype=float).T
    lon, lat = np.deg2rad(lon), np.deg2rad(lat)
    a, f = 6378137., 1 / 298.257223563
    e2 = f * (2 - f)
    n = a / np.sqrt(1 - e2 * np.sin(lat) ** 2)
    return np.stack(((n + height) * np.cos(lat) * np.cos(lon),
                     (n + height) * np.cos(lat) * np.sin(lon),
                     (n * (1 - e2) + height) * np.sin(lat)), axis=-1)


def enu(lon_lat_height, origin):
    lon, lat = np.deg2rad(origin[:2])
    slon, clon, slat, clat = np.sin(lon), np.cos(lon), np.sin(lat), np.cos(lat)
    rotation = np.array([[-slon, clon, 0], [-slat * clon, -slat * slon, clat],
                         [clat * clon, clat * slon, slat]])
    return (ecef(lon_lat_height) - ecef(origin)) @ rotation.T


def similarity(source, target):
    """Least-squares similarity with a proper rotation, using row vectors."""
    origin, destination = source.mean(axis=0), target.mean(axis=0)
    a, b = source - origin, target - destination
    u, singular, vt = np.linalg.svd(a.T @ b)
    if singular[0] <= 0 or singular[1] < singular[0] * 1e-5:
        raise ValueError("Degenerate camera geometry")
    signs = np.ones(a.shape[1])
    signs[-1] = np.sign(np.linalg.det(u @ vt))
    rotation = (u * signs) @ vt
    scale = float((singular @ signs) / np.sum(a * a))
    return scale, rotation, destination - scale * origin @ rotation


def robust_similarity(source, target):
    """Deterministic RANSAC and a robust refit. Residuals describe the fit."""
    n = len(source)
    dimensions = source.shape[1]
    minimum = max(4, dimensions)
    if n < minimum:
        raise ValueError("Insufficient GPS control")
    rng = np.random.default_rng(42)
    spread = np.linalg.norm(np.ptp(target, axis=0))
    tolerance = max(2., min(15., spread * .025))
    best = None
    for sample in [np.arange(n), *[rng.choice(n, minimum, replace=False) for _ in range(72)]]:
        try:
            s, r, t = similarity(source[sample], target[sample])
        except ValueError:
            continue
        residuals = np.linalg.norm(s * source @ r + t - target, axis=1)
        mask = residuals <= tolerance
        score = (int(mask.sum()), -float(np.median(residuals)))
        if best is None or score > best[0]:
            best = (score, mask)
    if best is None or best[0][0] < minimum or best[0][0] * 2 < n:
        raise ValueError("Inconsistent GPS control")
    mask = best[1]
    s, r, t = similarity(source[mask], target[mask])
    residuals = np.linalg.norm(s * source @ r + t - target, axis=1)
    mask = residuals <= tolerance
    if mask.sum() < minimum or mask.sum() * 2 < n:
        raise ValueError("Inconsistent GPS control")
    return s, r, t, residuals, mask, tolerance


def compare_gps(cameras):
    known = [cam for cam in cameras if cam["gps"]]
    result = {"type": "sfm-local", "gpsCameras": len(known), "reason": "insufficient-control", "verticalDatum": None}
    if len(known) < 4:
        return result
    geographic = np.array([[cam["gps"]["longitude"], cam["gps"]["latitude"], 0.] for cam in known])
    xyz = np.array([cam["center"] for cam in known])
    # ECEF mean avoids a longitude discontinuity around ±180°.
    average = ecef(geographic).mean(axis=0)
    origin = np.array([np.rad2deg(np.arctan2(average[1], average[0])), np.median(geographic[:, 1]), 0.])
    en = enu(geographic, origin)[:, :2]
    if np.linalg.norm(np.ptp(en, axis=0)) < 3:
        return result | {"reason": "insufficient-gps-baseline"}
    ellipsoid = [next((field["value"] for field in cam["gps"]["heights"].values()
                       if field.get("reference") == "wgs84_ellipsoid" and field.get("unit") == "m"), None) for cam in known]
    compatible = [i for i, height in enumerate(ellipsoid) if height is not None]
    if len(compatible) >= 4:
        controls = geographic[compatible].copy()
        controls[:, 2] = [ellipsoid[i] for i in compatible]
        datum_origin = origin.copy()
        datum_origin[2] = np.median(controls[:, 2])
        target = enu(controls, datum_origin)
        try:
            scale, rotation, translation, residuals, mask, tolerance = robust_similarity(xyz[compatible], target)
        except ValueError:
            pass
        else:
            fitted = scale * xyz[compatible] @ rotation + translation
            return {"type": "wgs84-enu-similarity", "gpsCameras": len(known), "fitInliers": int(mask.sum()),
                    "verticalDatum": "WGS84 ellipsoid", "originLonLatHeight": datum_origin.tolist(),
                    "scale": scale, "rotationRowVector": rotation.tolist(), "translationENU": translation.tolist(),
                    "fitThresholdM": tolerance, "rmseFitInliersM": float(np.sqrt(np.mean(residuals[mask] ** 2))),
                    "residuals": [{"photo": known[i]["photo"], "source": known[i]["source"], "gpsENU": target[j].tolist(),
                                   "fitENU": fitted[j].tolist(), "residualM": float(residuals[j]), "inFit": bool(mask[j])}
                                  for j, i in enumerate(compatible)]}
    center = xyz.mean(axis=0)
    _, singular, vt = np.linalg.svd(xyz - center, full_matrices=False)
    if singular[0] <= 0 or singular[1] < singular[0] * 1e-5:
        return result | {"reason": "degenerate-camera-baseline"}
    # A PCA plane allows a horizontal fit even for nearly planar flight tracks.
    plane = vt[:2].T
    xy = (xyz - center) @ plane
    if np.linalg.det(xy.T @ (en - en.mean(axis=0))) < 0:
        plane[:, 1] *= -1
        xy[:, 1] *= -1
    try:
        scale, rotation, translation, residuals, mask, tolerance = robust_similarity(xy, en)
    except ValueError:
        return result | {"reason": "horizontal-fit-unreliable"}
    fitted = scale * xy @ rotation + translation
    return {"type": "horizontal-diagnostic", "gpsCameras": len(known), "fitInliers": int(mask.sum()),
            "verticalDatum": None, "reference": "WGS84 east/north tangent plane at reference ellipsoid",
            "originLonLat": origin[:2].tolist(), "scaleEstimate": scale, "pcaCenterLocal": center.tolist(),
            "pcaPlane": plane.tolist(), "horizontalRotation": rotation.tolist(), "translationEN": translation.tolist(),
            "thinness": float(singular[2] / singular[1]), "fitThresholdM": tolerance,
            "rmseFitInliersM": float(np.sqrt(np.mean(residuals[mask] ** 2))),
            "residuals": [{"photo": cam["photo"], "source": cam["source"], "gpsEN": en[i].tolist(),
                           "fitEN": fitted[i].tolist(), "residualM": float(residuals[i]), "inFit": bool(mask[i])}
                          for i, cam in enumerate(known)]}


def matching_pairs(images, settings, advanced=()):
    names = [image["file"] for image in images]
    ids = {image["id"]: image["file"] for image in images}
    pairs = set()

    def add(a, b):
        if a != b:
            pairs.add(tuple(sorted((a, b))))

    if len(names) <= settings["exhaustiveUpTo"]:
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                add(a, b)
    else:
        sources = {}
        for image in images:
            sources.setdefault(image["source"], []).append(image["file"])
        for source in sources.values():
            for i, a in enumerate(source):
                for b in source[i + 1:i + 1 + settings["sequence"]]:
                    add(a, b)
        known = [img for img in images if img["gps"]]
        if known:
            llh = [[img["gps"]["longitude"], img["gps"]["latitude"], 0] for img in known]
            xyz = ecef(llh)
            for i, a in enumerate(known):
                distances = np.sum((xyz - xyz[i]) ** 2, axis=1)
                for j in np.argsort(distances, kind="stable")[:1 + settings["neighbors"]]:
                    add(a["file"], known[j]["file"])
        # A few representative links per pair of sources also cover collections without GPS.
        groups = list(sources.values())
        for i, a in enumerate(groups):
            for b in groups[i + 1:]:
                for first in (a[0], a[len(a) // 2], a[-1]):
                    for second in (b[0], b[len(b) // 2], b[-1]):
                        add(first, second)
    reused = set()
    for a, b in advanced:
        if a in ids and b in ids and a != b:
            reused.add(tuple(sorted((ids[a], ids[b]))))
    return sorted(pairs | reused), len(reused), len(reused - pairs)
