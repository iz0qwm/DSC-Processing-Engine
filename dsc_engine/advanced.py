"""Local feature detection, candidate selection and geometric verification."""

import hashlib
import io
import json
import math
import os
from collections import defaultdict
from dataclasses import asdict, dataclass
from itertools import combinations
from time import perf_counter

import numpy as np
from PIL import Image

from . import check_cancel
from .quality import cv2
from .quick_check import MAX_IMAGE_PIXELS

MODULE_ID = "field-check.advanced"
MODULE_VERSION = "1.0.0"
PREPROCESSING = "primary-jpeg-gray-stored-orientation"
MAX_PHOTOS = 15000
GRID = 6


@dataclass(frozen=True)
class Settings:
    preset: str = "rapid"
    algorithm: str = "ORB"
    max_side: int = 1024
    max_points: int = 850
    sequence: int = 3
    neighbours: int = 7
    radius_m: int = 85
    ratio: float = .80
    tolerance_px: float = 2.
    robust_inliers: int = 24
    robust_ratio: float = .48
    robust_spread: float = .10


def configure(preset="rapid", *, sequence=None, radius_m=None):
    if preset == "rapid":
        settings = Settings()
    elif preset == "deep":
        settings = Settings(preset="deep", algorithm="SIFT", max_side=1536, max_points=1200,
                            sequence=4, neighbours=10, ratio=.76)
    else:
        raise ValueError("Configurazione Advanced Check sconosciuta.")
    if sequence is not None and (type(sequence) is not int or not 1 <= sequence <= 10):
        raise ValueError("Finestra sequenziale non valida.")
    if radius_m is not None and (type(radius_m) is not int or not 10 <= radius_m <= 300):
        raise ValueError("Raggio di ricerca non valido.")
    return Settings(**{**asdict(settings), "sequence": sequence or settings.sequence, "radius_m": radius_m or settings.radius_m})


def available():
    return cv2 is not None and all(hasattr(cv2, key) for key in ("ORB_create", "SIFT_create", "USAC_MAGSAC"))


def descriptor(settings):
    return {"id": MODULE_ID, "version": MODULE_VERSION, "backend": "OpenCV", "backendVersion": cv2.__version__ if available() else None,
            "settings": asdict(settings), "preprocessing": PREPROCESSING,
            "matching": "BF k=2, ratio bidirezionale e verifica reciproca",
            "distance": "Hamming" if settings.algorithm == "ORB" else "L2",
            "geometry": "USAC_MAGSAC fondamentale e omografia", "featureGrid": GRID}


def digest_key(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def feature_key(photo, settings):
    return digest_key([photo["sha256"], photo.get("frame", {}).get("index", 0), value(photo, "orientation") or 1,
                       MODULE_VERSION, cv2.__version__, PREPROCESSING, settings.algorithm, settings.max_side, settings.max_points])


def value(photo, name):
    return photo.get("metadata", {}).get(name, {}).get("value")


def distribution(points, width, height):
    if not len(points):
        return {"occupied": 0, "extent": 0., "concentration": 0., "lineRatio": 0., "grid": [0] * (GRID * GRID)}
    normal = np.asarray(points, dtype=np.float32) / np.float32((width, height))
    bins = np.clip(np.floor(normal * GRID), 0, GRID - 1).astype(int)
    counts = np.bincount(bins[:, 0] + GRID * bins[:, 1], minlength=GRID * GRID)
    hull = cv2.convexHull(normal)
    singular = np.linalg.svd(normal - normal.mean(axis=0), compute_uv=False)
    return {"occupied": round(np.count_nonzero(counts) / (GRID * GRID), 4),
            "extent": round(cv2.contourArea(hull), 4), "concentration": round(float(counts.max() / len(points)), 4),
            "lineRatio": round(float(singular[-1] / singular[0]), 4) if len(singular) == 2 and singular[0] else 0.,
            "grid": counts.tolist()}


def detect(gray, settings):
    detector = cv2.ORB_create(nfeatures=settings.max_points) if settings.algorithm == "ORB" else cv2.SIFT_create(nfeatures=settings.max_points)
    keys, descriptors = detector.detectAndCompute(gray, None)
    if descriptors is None:
        dtype, length = (np.uint8, 32) if settings.algorithm == "ORB" else (np.float32, 128)
        return np.empty((0, 5), np.float32), np.empty((0, length), dtype)
    points = np.float32([[*k.pt, k.size, k.angle, k.response] for k in keys])
    return points[:settings.max_points], descriptors[:settings.max_points]


def extract(path, stamp, photo, settings, stop):
    start = perf_counter()
    with path.open("rb") as handle:
        expected = tuple(map(int, stamp.split(":")))
        stat = os.fstat(handle.fileno())
        if (stat.st_size, stat.st_mtime_ns, stat.st_ino) != (expected[0], expected[1], expected[3]):
            raise FileNotFoundError
        h = hashlib.sha256()
        while chunk := handle.read(1024 * 1024):
            check_cancel(stop)
            h.update(chunk)
        if h.hexdigest() != photo["sha256"]:
            raise FileNotFoundError
        handle.seek(0)
        with Image.open(handle, formats=["JPEG"]) as image:
            image.seek(photo.get("frame", {}).get("index", 0))
            width, height = image.size
            if width * height > MAX_IMAGE_PIXELS:
                raise ValueError("JPEG oltre il limite di analisi.")
            image.thumbnail((settings.max_side, settings.max_side), Image.Resampling.LANCZOS)
            gray = np.asarray(image.convert("L"))
        end = os.fstat(handle.fileno())
        if (end.st_size, end.st_mtime_ns, end.st_ino) != (expected[0], expected[1], expected[3]):
            raise FileNotFoundError
    h, w = gray.shape
    reading = perf_counter() - start
    check_cancel(stop)
    points, descriptors = detect(gray, settings)
    data = {"size": [w, h], "original": [width, height], "scale": [width / w, height / h], "orientation": value(photo, "orientation") or 1,
            "count": len(points), "distribution": distribution(points[:, :2], w, h),
            "seconds": {"read": reading, "detectAndDescribe": perf_counter() - start - reading}}
    return data, points, descriptors


def pack_features(points, descriptors):
    stream = io.BytesIO()
    np.savez_compressed(stream, points=points, descriptors=descriptors)
    return stream.getvalue()


def unpack_features(blob):
    with np.load(io.BytesIO(blob), allow_pickle=False) as arrays:
        return arrays["points"], arrays["descriptors"]


def reciprocal(first, second, settings):
    if min(len(first), len(second)) < 2:
        return 0, 0, []
    matcher = cv2.BFMatcher(cv2.NORM_HAMMING if settings.algorithm == "ORB" else cv2.NORM_L2)

    def ratio_matches(source, target):
        nearest = matcher.knnMatch(source, target, k=2)
        return len(nearest), {p.queryIdx: p.trainIdx for p, q in nearest if p.distance < settings.ratio * q.distance}

    tentative, forward = ratio_matches(first, second)
    _, reverse = ratio_matches(second, first)
    return tentative, len(forward), [(i, j) for i, j in forward.items() if reverse.get(j) == i]


def geometric_model(name, a, b, tolerance):
    try:
        if name == "fundamental" and len(a) >= 8:
            matrix, mask = cv2.findFundamentalMat(a, b, cv2.USAC_MAGSAC, tolerance, .995, 1600)
        elif name == "homography" and len(a) >= 4:
            matrix, mask = cv2.findHomography(a, b, cv2.USAC_MAGSAC, tolerance, maxIters=1400, confidence=.995)
        else:
            return None
    except cv2.error:
        return None
    if matrix is None or mask is None or matrix.shape != (3, 3) or not np.isfinite(matrix).all():
        return None
    keep = mask.ravel().astype(bool)
    if not keep.any():
        return None
    aa, bb = a[keep], b[keep]
    if name == "fundamental":
        x = np.column_stack((aa, np.ones(len(aa))))
        y = np.column_stack((bb, np.ones(len(bb))))
        fx, fy = x @ matrix.T, y @ matrix
        errors = np.abs(np.einsum("ij,ij->i", y, fx)) / np.sqrt(np.maximum(1e-12, (fx[:, :2] ** 2 + fy[:, :2] ** 2).sum(axis=1)))
        metric = "sqrt_sampson_px"
    else:
        try:
            inverse = np.linalg.inv(matrix)
        except np.linalg.LinAlgError:
            return None
        projected = cv2.perspectiveTransform(aa.reshape(-1, 1, 2), matrix).reshape(-1, 2)
        returned = cv2.perspectiveTransform(bb.reshape(-1, 1, 2), inverse).reshape(-1, 2)
        errors = np.sqrt(((projected - bb) ** 2 + (returned - aa) ** 2).sum(axis=1) / 2)
        metric = "symmetric_transfer_rms_px"
    errors = errors[np.isfinite(errors)]
    return {"model": name, "matrix": matrix.tolist(), "count": int(keep.sum()), "metric": metric,
            "medianPx": float(np.median(errors)) if len(errors) else None}, keep


def verify(a, b, first_size, second_size, settings):
    # Equal-scale analysis coordinates make pixel thresholds comparable across different JPEG sizes.
    reference = min(max(first_size), max(second_size))
    left = np.float32(a * (reference / max(first_size)))
    right = np.float32(b * (reference / max(second_size)))
    f = geometric_model("fundamental", left, right, settings.tolerance_px)
    h = geometric_model("homography", left, right, settings.tolerance_px)
    flags = []
    if h and (not f or h[0]["count"] >= .9 * f[0]["count"]) and h[0]["count"] >= 12:
        flags.append("homography_dominant")
    chosen = f if f and f[0]["count"] >= 12 else h or f
    if not chosen:
        return {"class": "insufficient" if len(a) < 12 else "unverified", "inliers": 0, "ratio": 0.,
                "model": None, "models": {}, "flags": [], "referencePixels": reference}, np.zeros(len(a), dtype=bool)
    model, keep = chosen
    first = distribution(a[keep], *first_size)
    second = distribution(b[keep], *second_size)
    spread = min(first["extent"], second["extent"])
    ratio = model["count"] / len(a)
    if spread < .035 or min(first["lineRatio"], second["lineRatio"]) < .06:
        flags.append("concentrated_or_collinear")
    if model["count"] >= 12 and spread >= .025 and ratio >= .30:
        if "concentrated_or_collinear" in flags:
            classification = "ambiguous"
        elif model["count"] >= settings.robust_inliers and ratio >= settings.robust_ratio and spread >= settings.robust_spread and not flags:
            classification = "robust"
        else:
            classification = "weak"
    else:
        classification = "insufficient"
    return {"class": classification, "inliers": model["count"], "ratio": round(ratio, 4), "spread": spread,
            "distribution": [first, second], "referencePixels": reference, "model": model,
            "models": {r[0]["model"]: r[0] for r in (f, h) if r}, "flags": flags}, keep


def measure_pair(first, second, settings):
    a, pa, da = first
    b, pb, db = second
    start = perf_counter()
    tentative, passed, matches = reciprocal(da, db, settings)
    match_seconds = perf_counter() - start
    indices = np.asarray(matches, dtype=np.int32).reshape(-1, 2)
    left, right = pa[indices[:, 0], :2], pb[indices[:, 1], :2]
    result, mask = verify(left, right, a["size"], b["size"], settings)
    detail = np.column_stack((left / a["size"], right / b["size"], mask)).round(6).tolist()
    result.update(points=[len(pa), len(pb)], tentative=tentative, afterRatio=passed, reciprocal=len(matches),
                  outliers=len(matches) - result["inliers"], seconds={"matching": match_seconds, "geometry": perf_counter() - start - match_seconds})
    return result, detail


def candidate_pairs(nodes, settings, boxes=None):
    """Bounded temporal alternatives, spatial neighbours and measured footprint intersections."""
    boxes = boxes or {}
    candidates = defaultdict(set)

    def add(a, b, reason):
        if a != b:
            candidates[tuple(sorted((a, b)))].add(reason)

    groups = defaultdict(list)
    acquisition = {}
    for node in nodes:
        groups[node["job"]].append(node)
        acquisition[node["id"]] = node["job"]
    for group in groups.values():
        group.sort(key=lambda n: ((value(n["photo"], "capturedAt") or ""), n["path"]))
        for i, node in enumerate(group):
            for other in group[i + 1:i + 1 + settings.sequence]:
                add(node["id"], other["id"], "sequence")
    if len(nodes) <= 24:
        for a, b in combinations(nodes, 2):
            add(a["id"], b["id"], "small_set")
    for first, second in zip(groups.values(), list(groups.values())[1:]):
        if not any(n.get("geo") for n in first) or not any(n.get("geo") for n in second):
            for offset in range(3):
                for a, b in [(first[-1 - min(offset, len(first)-1)], second[min(offset, len(second)-1)]),
                             (first[min(offset, len(first)-1)], second[-1 - min(offset, len(second)-1)])]:
                    add(a["id"], b["id"], "group_boundary")
    reference = next((node["geo"] for node in nodes if node.get("geo")), None)
    radius = settings.radius_m
    bins = defaultdict(list)
    positions = {}
    if reference:
        lon0, lat0 = reference
        for node in nodes:
            if not node.get("geo"):
                continue
            lon, lat = node["geo"]
            x = ((lon - lon0 + 180) % 360 - 180) * 111320 * math.cos(math.radians(lat0))
            y = (lat - lat0) * 111320
            positions[node["id"]] = (x, y)
            bins[math.floor(x / radius), math.floor(y / radius)].append((node["id"], x, y))
        for photo_id, (x, y) in positions.items():
            i, j = math.floor(x / radius), math.floor(y / radius)
            near = []
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    bucket = bins[i + dx, j + dy]
                    stride = max(1, (len(bucket) + 255) // 256)
                    for target, X, Y in bucket[::stride]:
                        distance = math.hypot(X - x, Y - y)
                        if target != photo_id and distance <= radius:
                            near.append((distance, target))
            nearest = sorted(near)
            for _, target in nearest[:settings.neighbours]:
                add(photo_id, target, "nearby")
            for _, target in [item for item in nearest if acquisition[item[1]] != acquisition[photo_id]][:3]:
                add(photo_id, target, "cross_acquisition")
    # Sweep footprint rectangles generated from the existing Scene Coverage model.
    live = []
    hashed = {node["id"] for node in nodes}
    for photo_id, (x, y, X, Y) in sorted(((k, v) for k, v in boxes.items() if k in hashed), key=lambda item: item[1][0]):
        live = [(key, box) for key, box in live if box[2] + 8 >= x]
        stride = max(1, (len(live) + 511) // 512)
        overlaps = [(max(0., min(X, box[2]) - max(x, box[0])) * max(0., min(Y, box[3]) - max(y, box[1])), key)
                    for key, box in live[::stride] if box[1] <= Y + 8 and box[3] >= y - 8]
        for _, key in sorted(overlaps, reverse=True)[:settings.neighbours]:
            add(photo_id, key, "footprint_extent")
        live.append((photo_id, (x, y, X, Y)))
    return [(a, b, sorted(reasons)) for (a, b), reasons in sorted(candidates.items())]
