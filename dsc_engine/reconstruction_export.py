"""On-demand portable exports. Native COLMAP files are read-only."""

import csv
import io
import json
import math
import sqlite3
import struct
import zipfile
from contextlib import closing

import numpy as np

from . import reconstruction as R
from .reconstruction_reference import transform


def csv_name(text):
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def camera_csv(models, reference=None):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(["model", "photo_name", "photo_id", "source_id", "camera_id", "x", "y", "z",
                     "units", "points", "mean_error_px", "track_observations"])
    for model in models:
        for cam in model["cameras"]:
            error = cam["reprojectionPx"] or {}
            xyz = transform(reference, cam["center"]) if reference else cam["center"]
            writer.writerow([model["id"], csv_name(cam["name"]), cam["photo"], cam["source"], cam["cameraId"],
                             *xyz, reference["unit"] if reference else "sfm", cam["points"], error.get("mean"), error.get("count")])
    return buffer.getvalue().encode("utf-8-sig")


def enu_to_wgs84(xyz, origin):
    """Convert ENU to WGS84 longitude, latitude and ellipsoid height."""
    lon, lat = np.deg2rad(origin[:2])
    slon, clon, slat, clat = np.sin(lon), np.cos(lon), np.sin(lat), np.cos(lat)
    rotation = np.array([[-slon, clon, 0], [-slat * clon, -slat * slon, clat],
                         [clat * clon, clat * slon, slat]])
    x, y, z = R.ecef(origin) + np.asarray(xyz) @ rotation
    a = 6378137.
    e2 = (2 - 1 / 298.257223563) / 298.257223563
    planar = math.hypot(x, y)
    if planar < 1e-8:
        return [0., math.copysign(90., z), abs(z) - a * math.sqrt(1 - e2)]
    latitude = math.atan2(z, planar * (1 - e2))
    for _ in range(8):
        radius = a / math.sqrt(1 - e2 * math.sin(latitude) ** 2)
        latitude = math.atan2(z + e2 * radius * math.sin(latitude), planar)
    height = planar * math.cos(latitude) + z * math.sin(latitude) - a * math.sqrt(1 - e2 * math.sin(latitude) ** 2)
    return [math.degrees(math.atan2(y, x)), math.degrees(latitude), height]


def geojson(model, reference, key):
    if key not in ("horizontal", "enu") or "geographicOrigin" not in reference:
        raise ValueError("Riferimento geografico non disponibile.")
    features = []
    for camera in model["cameras"]:
        xyz = transform(reference, camera["center"])
        coordinate = enu_to_wgs84(xyz if key == "enu" else [xyz[0], xyz[1], 0], reference["geographicOrigin"])
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": coordinate if key == "enu" else coordinate[:2]},
                         "properties": {"model": model["id"], "name": camera["name"], "photoId": camera["photo"],
                                        "sourceId": camera["source"], "relativeHeightM": float(xyz[2]) if key == "horizontal" else None}})
    return {"type": "FeatureCollection", "features": features, "dscReference": reference}


def ply(database, path, model, reference):
    point = struct.Struct("<dddBBB")
    rotation = np.asarray(reference["rotation"])
    translation = np.asarray(reference["translation"])
    scale = reference["scale"]
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db, path.open("wb") as file:
        count = db.execute("SELECT COUNT(*) FROM points WHERE model=?", (model["id"],)).fetchone()[0]
        if count != model["points"]:
            raise ValueError("Inventario punti incoerente.")
        definition = {key: reference[key] for key in ("label", "method", "scale", "rotation", "translation", "unit",
                                                       "geographicOrigin", "vertical") if key in reference}
        file.write((f"ply\nformat binary_little_endian 1.0\ncomment dsc_reference {json.dumps(definition)}\nelement vertex {count}\n"
                    "property double x\nproperty double y\nproperty double z\n"
                    "property uchar red\nproperty uchar green\nproperty uchar blue\nend_header\n").encode("ascii"))
        rows = db.execute("SELECT data FROM points WHERE model=? ORDER BY id", (model["id"],))
        while batch := rows.fetchmany(2048):
            data = [json.loads(row[0]) for row in batch]
            xyz = np.asarray([row["xyz"] for row in data]) @ rotation * scale + translation
            file.write(b"".join(point.pack(*coordinate, *row["rgb"]) for coordinate, row in zip(xyz, data)))


def selected_archive(directory, database, report, model, key, *, native=False):
    reference = model["references"]["available"][key]
    archive_path = directory / "model.zip"
    if native:
        native_dir = database.parent / "models" / str(model["id"])
        files = sorted(file for file in native_dir.iterdir() if file.suffix == ".bin" and file.is_file())
        if not files:
            raise FileNotFoundError
    else:
        path = directory / "points.ply"
        ply(database, path, model, reference)
        files = [path]
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        for file in files:
            archive.write(file, file.name)
        archive.writestr("reference.json", json.dumps({"model": model["id"], "acquisition": report.get("title"),
                                                      "run": report["id"], "reference": reference}, ensure_ascii=False))
        archive.writestr("cameras.csv", camera_csv([model], reference))
    return archive_path
