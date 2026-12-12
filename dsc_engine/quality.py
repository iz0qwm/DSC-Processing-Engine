"""Versioned luminance measurements and acquisition-relative indications."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from statistics import median

import numpy as np
from PIL import Image, ImageFilter

try:
    import cv2
except ImportError:
    cv2 = None

MODULE_ID = "field-check.quick"
MODULE_VERSION = "1.0.0"
BACKEND = "opencv" if cv2 is not None else "numpy-fallback"
BACKEND_VERSION = cv2.__version__ if cv2 is not None else np.__version__


@dataclass(frozen=True)
class Settings:
    max_side_px: int = 1024
    dark_level: int = 4
    bright_level: int = 251
    clipping_fraction: float = 0.20
    detail_gradient: float = 14.0
    minimum_contrast: float = 12.0
    minimum_texture_fraction: float = 0.015
    relative_sharpness_ratio: float = 0.38
    minimum_peer_images: int = 5
    directional_ratio: float = 0.35
    near_hash_distance: int = 4
    near_tone_distance: float = 6.0
    near_structure_similarity: float = 0.90

    def __post_init__(self):
        integers = (self.max_side_px, self.dark_level, self.bright_level, self.minimum_peer_images, self.near_hash_distance)
        if not (all(type(value) is int for value in integers)
                and 64 <= self.max_side_px <= 2048 and 0 <= self.dark_level < self.bright_level <= 255
                and 0 < self.clipping_fraction <= 1 and 0 < self.detail_gradient <= 255
                and 0 < self.minimum_contrast <= 255 and 0 < self.minimum_texture_fraction <= 1
                and 0 < self.relative_sharpness_ratio < 1 and self.minimum_peer_images >= 5
                and 0 < self.directional_ratio < 1 and 0 <= self.near_hash_distance <= 4
                and 0 <= self.near_tone_distance <= 255 and 0 < self.near_structure_similarity <= 1):
            raise ValueError("Parametri qualità fuori intervallo.")


ORIENTATION = {2: Image.Transpose.FLIP_LEFT_RIGHT, 3: Image.Transpose.ROTATE_180,
               4: Image.Transpose.FLIP_TOP_BOTTOM, 5: Image.Transpose.TRANSPOSE,
               6: Image.Transpose.ROTATE_270, 7: Image.Transpose.TRANSVERSE, 8: Image.Transpose.ROTATE_90}


def small_gray(image, max_side, orientation):
    image = image.convert("L")
    if orientation in ORIENTATION:
        image = image.transpose(ORIENTATION[orientation])
    ratio = min(1, max_side / max(image.size))
    size = tuple(max(1, round(dimension * ratio)) for dimension in image.size)
    if cv2 is not None:
        pixels = np.asarray(image)
        return pixels if size == image.size else cv2.resize(pixels, size, interpolation=cv2.INTER_AREA)
    return np.asarray(image.resize(size, Image.Resampling.BOX))


def derivatives(gray):
    if min(gray.shape) < 3:
        empty = np.zeros(1, dtype=np.float32)
        return empty, empty, empty
    pixels = gray.astype(np.float32)
    if cv2 is not None:
        filtered = (cv2.Laplacian(pixels, cv2.CV_32F), cv2.Sobel(pixels, cv2.CV_32F, 1, 0),
                    cv2.Sobel(pixels, cv2.CV_32F, 0, 1))
        return tuple(layer[1:-1, 1:-1] for layer in filtered)
    center = pixels[1:-1, 1:-1]
    top, bottom, left, right = pixels[:-2, 1:-1], pixels[2:, 1:-1], pixels[1:-1, :-2], pixels[1:-1, 2:]
    tl, tr, bl, br = pixels[:-2, :-2], pixels[:-2, 2:], pixels[2:, :-2], pixels[2:, 2:]
    return (top + bottom + left + right - 4 * center,
            tr + 2 * right + br - tl - 2 * left - bl,
            bl + 2 * bottom + br - tl - 2 * top - tr)


def measure(image, settings, orientation=1):
    gray = small_gray(image, settings.max_side_px, orientation)
    lap, dx, dy = derivatives(gray)
    dx, dy = dx / 8, dy / 8
    minimum, maximum = np.percentile(gray, [5, 95])
    details = np.hypot(dx, dy) >= settings.detail_gradient
    layout = [round(float(part.mean()), 4) for row in np.array_split(details, min(4, details.shape[0]), axis=0)
              for part in np.array_split(row, min(4, row.shape[1]), axis=1)] if details.ndim == 2 else []
    miniature = Image.fromarray(gray)
    dhash_grid = np.asarray(miniature.resize((9, 8), Image.Resampling.BOX))
    hash_bytes = np.packbits(dhash_grid[:, 1:] > dhash_grid[:, :-1]).tobytes()
    tone = np.asarray(miniature.resize((8, 8), Image.Resampling.BOX)).ravel().tolist()
    # Separate local structure from broad luminance, which can match unrelated surfaces.
    detail_thumbnail = miniature.resize((48, 48), Image.Resampling.BOX)
    residual = np.asarray(detail_thumbnail, dtype=np.int16) - np.asarray(detail_thumbnail.filter(ImageFilter.GaussianBlur(1.25)), dtype=np.int16)
    structure = residual.clip(-128, 127).astype(np.int8).tobytes().hex()
    return {
        "analysisWidthPx": int(gray.shape[1]), "analysisHeightPx": int(gray.shape[0]),
        "sharpness": round(float(lap.var()), 4),
        "gradientXEnergy": round(float(np.mean(dx ** 2)), 4),
        "gradientYEnergy": round(float(np.mean(dy ** 2)), 4),
        "contrastP95P05": round(float(maximum - minimum), 4),
        "darkFraction": round(float(np.mean(gray <= settings.dark_level)), 6),
        "brightFraction": round(float(np.mean(gray >= settings.bright_level)), 6),
        "detailFraction": round(float(details.mean()), 6), "detailGrid": layout,
        "luminanceHistogram": np.bincount(gray.ravel(), minlength=256).tolist(),
        "dhash": hash_bytes.hex(), "tone": tone, "structure": structure,
    }


def anomaly(code, status, related=None):
    result = {"code": code, "status": status}
    if related:
        result["relatedPhotoId"] = related
    return result


def ratio(metrics):
    return (metrics["gradientXEnergy"] + 0.01) / (metrics["gradientYEnergy"] + 0.01)


def structure_similarity(first, second):
    if not first or not second:
        return 0.0
    left = np.frombuffer(bytes.fromhex(first), dtype=np.int8).astype(np.float32)
    right = np.frombuffer(bytes.fromhex(second), dtype=np.int8).astype(np.float32)
    energy = float(np.linalg.norm(left) * np.linalg.norm(right))
    return float(np.dot(left, right) / energy) if energy else 0.0


def assess(photos, settings):
    """Use at most one exact copy per group; keep near matches as a review cue."""
    hashes, cohorts = {}, defaultdict(list)
    for photo in photos:
        photo["flags"] = []
        metrics = photo["metrics"]
        digest = photo["sha256"]
        if photo["integrity"] != "ok":
            photo["flags"].append(anomaly(photo["integrity"], "critical"))
        if digest and digest in hashes:
            photo["flags"].append(anomaly("exact_duplicate", "warning", hashes[digest]))
        elif digest:
            hashes[digest] = photo["id"]
        if metrics is None:
            continue
        if metrics["darkFraction"] >= settings.clipping_fraction:
            photo["flags"].append(anomaly("dark_clipping", "warning"))
        if metrics["brightFraction"] >= settings.clipping_fraction:
            photo["flags"].append(anomaly("bright_clipping", "warning"))
        if metrics["contrastP95P05"] < settings.minimum_contrast or metrics["detailFraction"] < settings.minimum_texture_fraction:
            photo["flags"].append(anomaly("limited_texture", "warning"))
        meta = photo["metadata"]
        profile = tuple(meta.get(key, {}).get("value") for key in (
            "make", "cameraModel", "lensModel", "focalLengthMm", "widthPx", "heightPx", "orientation"))
        if not any(flag["code"] == "exact_duplicate" for flag in photo["flags"]):
            cohorts[profile].append(photo)

    # Five disjoint bands ensure a shared band for a Hamming distance of at most four.
    bands = ((0, 13), (13, 13), (26, 13), (39, 13), (52, 12))
    for peers in cohorts.values():
        reference = [p for p in peers if not any(flag["code"] in ("limited_texture", "dark_clipping", "bright_clipping") for flag in p["flags"])]
        comparable = len(reference) >= settings.minimum_peer_images
        baseline_sharpness = median(p["metrics"]["sharpness"] for p in reference) if comparable else None
        baseline_direction = median(ratio(p["metrics"]) for p in reference) if comparable else None
        buckets = defaultdict(list)
        for photo in peers:
            metrics = photo["metrics"]
            photo["peerQuality"] = "regular" if comparable else "not_checked"
            if comparable and metrics["sharpness"] < baseline_sharpness * settings.relative_sharpness_ratio:
                photo["flags"].append(anomaly("low_relative_sharpness", "warning"))
                photo["peerQuality"] = "warning"
                direction = ratio(metrics) / baseline_direction
                if direction < settings.directional_ratio or direction > 1 / settings.directional_ratio:
                    photo["flags"].append(anomaly("directional_detail_loss", "warning"))
            if any(flag["code"] == "limited_texture" for flag in photo["flags"]):
                continue
            signature = int(metrics["dhash"], 16)
            keys = [(index, (signature >> start) & ((1 << length) - 1)) for index, (start, length) in enumerate(bands)]
            candidates = {previous["id"]: previous for key in keys for previous in buckets[key][-48:]}
            for previous in candidates.values():
                previous_metrics = previous["metrics"]
                distance = (signature ^ int(previous_metrics["dhash"], 16)).bit_count()
                if distance <= settings.near_hash_distance:
                    tone_distance = sum(abs(a - b) for a, b in zip(metrics["tone"], previous_metrics["tone"])) / 64
                    if tone_distance <= settings.near_tone_distance and structure_similarity(
                            metrics.get("structure"), previous_metrics.get("structure")) >= settings.near_structure_similarity:
                        photo["flags"].append(anomaly("near_duplicate", "warning", previous["id"]))
                        break
            for key in keys:
                buckets[key].append(photo)


def descriptor(settings):
    return {"id": MODULE_ID, "version": MODULE_VERSION, "backend": BACKEND,
            "backendVersion": BACKEND_VERSION, "settings": asdict(settings)}
