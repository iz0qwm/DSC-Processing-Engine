"""Derived frames for sparse models. All vectors use the COLMAP world frame as input."""

import numpy as np

from . import reconstruction as R


def unit(vector):
    length = np.linalg.norm(vector)
    if not np.isfinite(length) or length < 1e-8:
        raise ValueError("Undefined orientation")
    return vector / length


def basis(up, hint):
    z = unit(up)
    x = unit(hint - np.dot(hint, z) * z)
    return np.column_stack((x, np.cross(z, x), z))


def frame(label, method, rotation, scale=1., translation=None, **extra):
    return {"label": label, "method": method, "rotation": np.asarray(rotation).tolist(), "scale": float(scale),
            "translation": np.zeros(3).tolist() if translation is None else np.asarray(translation).tolist(),
            "unit": "sfm", **extra}


def transform(reference, xyz):
    return (np.asarray(xyz) @ np.asarray(reference["rotation"]) * reference["scale"] +
            np.asarray(reference["translation"]))


def orientation(cameras, center, pitches):
    if len(cameras) < 3 or not all("up" in camera and "direction" in camera for camera in cameras):
        return None, False
    centers = np.asarray([cam["center"] for cam in cameras])
    directions = np.asarray([cam["direction"] for cam in cameras])
    _, singular, axes = np.linalg.svd(centers - centers.mean(axis=0), full_matrices=False)
    median_direction = np.median(directions, axis=0)
    values = [pitches.get(camera["photo"]) for camera in cameras]
    known = [value for value in values if R.number(value, -180, 180)]
    nadir = len(known) >= max(3, len(cameras) * .6) and np.mean(np.asarray(known) <= -70) >= .8
    planar = singular[0] > 1e-8 and singular[1] > .07 * singular[0] and singular[2] < .28 * singular[1]
    toward_scene = abs(np.dot(median_direction, axes[2])) > .65
    try:
        if nadir and planar and toward_scene:
            normal = axes[2] * (-1 if np.dot(median_direction, axes[2]) > 0 else 1)
            rotation = basis(normal, axes[0])
            method = "Piano dei centri camera e inclinazione nadirale dei metadati"
        else:
            ups = np.asarray([cam["up"] for cam in cameras])
            vertical = unit(np.median(ups, axis=0))
            if nadir or np.mean(ups @ vertical > .8) < .75:
                # When a coherent surface has no attitude references, orient toward the camera side.
                if not planar or not toward_scene:
                    return None, False
                normal = axes[2] * (-1 if np.dot(median_direction, axes[2]) > 0 else 1)
                rotation = basis(normal, axes[0])
                method = "Lato dei centri camera rispetto alla superficie prevalente. Asse di vista locale"
            else:
                hint = np.cross(median_direction, vertical)
                rotation = basis(vertical, hint)
                method = "Verticale dell’immagine condivisa dalle camere. Asse di vista locale"
    except ValueError:
        return None, False
    return frame("SfM orientato", method, rotation, translation=-center @ rotation), nadir and planar and toward_scene


def horizontal(comparison, directions, oriented):
    if comparison.get("type") != "horizontal-diagnostic" or oriented is None:
        return None
    scale = comparison.get("scaleEstimate")
    residuals = [row for row in comparison["residuals"] if row["inFit"]]
    if len(residuals) < max(6, .75 * comparison["gpsCameras"]) or not R.number(scale, 1e-7, 1e7):
        return None
    measured = np.asarray([row["gpsEN"] for row in residuals])
    singular = np.linalg.svd(measured - measured.mean(axis=0), compute_uv=False)
    extent = np.linalg.norm(np.ptp(measured, axis=0))
    if (extent < 12 or singular[1] < .12 * singular[0] or comparison["thinness"] > .30 or
            comparison["rmseFitInliersM"] > min(4., .06 * extent)):
        return None
    planar = np.asarray(comparison["pcaPlane"]) @ np.asarray(comparison["horizontalRotation"])
    rotation = np.column_stack((planar, np.cross(planar[:, 0], planar[:, 1])))
    if np.dot(rotation[:, 2], np.asarray(oriented["rotation"])[:, 2]) < .90 or np.median(directions @ rotation[:, 2]) > -.55:
        return None
    origin = np.asarray(comparison["pcaCenterLocal"])
    translation = np.array([*comparison["translationEN"], 0.]) - scale * origin @ rotation
    return frame("Allineamento geografico orizzontale", "Fit orizzontale GPS, piano di volo nadirale e scala uniforme stimata",
                 rotation, scale, translation, unit="m", geographicOrigin=[*comparison["originLonLat"], 0.],
                 vertical="Z relativa al piano dei centri camera. Ancoraggio grafico all’ellissoide a 0 m")


def relative(cameras):
    if len(cameras) < 6 or len({cam["source"] for cam in cameras}) != 1:
        return None
    rows = []
    for cam in cameras:
        gps = cam.get("gps")
        height = (gps or {}).get("heights", {}).get("relativeAltitudeM", {})
        if height.get("reference") != "takeoff_relative" or not R.number(height.get("value"), -1500, 100000):
            continue
        rows.append((cam, height["value"]))
    if len(rows) < max(6, .8 * len(cameras)) or np.ptp([row[1] for row in rows]) < 4:
        return None
    ll = np.asarray([[cam["gps"]["longitude"], cam["gps"]["latitude"], 0.] for cam, _ in rows])
    origin = ll[0]
    targets = R.enu(ll, origin)
    targets[:, 2] = [height for _, height in rows]
    centers = np.asarray([cam["center"] for cam, _ in rows])
    if np.linalg.svd(centers - centers.mean(axis=0), compute_uv=False)[2] < .018 * np.linalg.norm(centers - centers.mean(axis=0)):
        return None
    try:
        scale, rotation, shift, residuals, mask, tolerance = R.robust_similarity(centers, targets)
    except ValueError:
        return None
    rms = float(np.sqrt(np.mean(residuals[mask] ** 2)))
    if mask.sum() < .8 * len(rows) or rms > min(3., np.ptp(targets[:, 2]) * .18):
        return None
    return frame("Locale metrico", "Fit 3D sperimentale, GPS e quote DJI dallo stesso decollo", rotation, scale, shift,
                 unit="m", vertical="Quota relativa al decollo DJI", controlThresholdM=tolerance,
                 horizontalOrigin=origin[:2].tolist(), rmsM=rms,
                 controls=[{"photo": cam["photo"], "residualM": float(residuals[i]), "inFit": bool(mask[i])}
                           for i, (cam, _) in enumerate(rows)])


def references(model, pitches):
    frames = {"local": frame("SfM nativo", "Coordinate originali COLMAP", np.eye(3))}
    reasons = {"orientated": "Orientamento automatico non univoco",
               "metric": "Scala uniforme o riferimento relativo insufficientemente vincolati",
               "horizontal": "Fit GPS e geometria nadirale insufficiente per un allineamento della scena",
               "enu": "Controlli WGS84 con quote ellissoidiche compatibili assenti o insufficienti"}
    cameras = model["cameras"]
    center = np.asarray(model["bounds"]["center"])
    oriented, nadir = orientation(cameras, center, pitches)
    if oriented:
        frames["orientated"] = oriented
    comparison = model.get("cameraReference") or {}
    if nadir:
        geographic = horizontal(comparison, np.asarray([cam["direction"] for cam in cameras]), oriented)
        if geographic:
            frames["horizontal"] = geographic
            rot = np.asarray(geographic["rotation"])
            s = geographic["scale"]
            frames["metric"] = frame("Locale metrico", "Scala uniforme stimata dal GPS orizzontale", rot, s,
                                     -s * center @ rot, unit="m", vertical="Altezza relativa rispetto all’origine locale")
    if "metric" not in frames:
        estimated = relative(cameras)
        if estimated:
            frames["metric"] = estimated
    if comparison.get("type") == "wgs84-enu-similarity":
        frames["enu"] = frame("Georeferenziato 3D", "Similitudine 3D con controlli ellissoidici WGS84",
                              comparison["rotationRowVector"], comparison["scale"], comparison["translationENU"],
                              unit="m", geographicOrigin=comparison["originLonLatHeight"], vertical="Ellissoide WGS84")
    return {"available": frames, "unavailable": {key: value for key, value in reasons.items() if key not in frames}}
