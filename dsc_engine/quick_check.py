"""The built-in Field Check module and its portable report contract."""

import csv
import hashlib
import json
import os
import tempfile
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from . import VERSION, check_cancel, quality
from .metadata import read_metadata

MODULE_ID = quality.MODULE_ID
SCHEMA = "dsc.field-check.report"
SCHEMA_VERSION = 1
MAX_IMAGE_PIXELS = 100_000_000


def configure(values=None):
    return quality.Settings(**(values or {}))


def descriptor(settings):
    return quality.descriptor(settings)


def process_input(path, stop, settings):
    photo = {"name": path.name, "bytes": None, "format": None, "sha256": None,
             "integrity": "unreadable_file", "metadata": {}, "metadataWarnings": [],
             "metrics": None, "peerQuality": "not_checked"}
    try:
        with path.open("rb") as handle:
            photo["bytes"] = os.fstat(handle.fileno()).st_size
            digest = hashlib.sha256()
            while block := handle.read(1024 * 1024):
                check_cancel(stop)
                digest.update(block)
            photo["sha256"] = digest.hexdigest()
            handle.seek(0)
            photo["integrity"] = "invalid_jpeg"
            # Pillow's JPEG plugin detects MPF and promotes the primary frame to MPO.
            with Image.open(handle, formats=["JPEG"]) as image:
                photo["format"] = image.format
                if image.format == "MPO":
                    photo["frame"] = {"index": 0, "count": image.n_frames}
                    image.seek(0)
                if image.width * image.height > MAX_IMAGE_PIXELS:
                    photo["integrity"] = "image_too_large"
                    return photo
                photo["metadata"], photo["metadataWarnings"] = read_metadata(image)
                check_cancel(stop)
                try:
                    image.load()
                except (OSError, ValueError, SyntaxError):
                    return photo
                orientation = photo["metadata"].get("orientation", {}).get("value", 1)
                photo["metrics"] = quality.measure(image, settings, orientation)
                photo["integrity"] = "ok"
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        photo["integrity"] = "image_too_large"
    except (UnidentifiedImageError, OSError, SyntaxError):
        pass
    return photo


def input_files(folder, stop):
    def failed(error):
        raise error

    for root, dirs, names in os.walk(folder, onerror=failed):
        check_cancel(stop)
        location = Path(root)
        dirs[:] = [name for name in sorted(dirs, key=str.casefold)
                   if not ((location / name).is_symlink() or (location / name).is_junction())]
        for name in sorted(names, key=str.casefold):
            check_cancel(stop)
            path = location / name
            if path.suffix.lower() in {".jpg", ".jpeg", ".jpe"} and not path.is_symlink() and path.is_file():
                yield path


def invalidate_input(photo):
    photo.update(integrity="file_changed", sha256=None, metadata={}, metadataWarnings=[], metrics=None)


def build_report(job, photos):
    module = json.loads(job["module"])
    quality.assess(photos, configure(module["settings"]))
    positioned = critical = warnings = metadata_warnings = 0
    for photo in photos:
        metrics = photo["metrics"]
        if metrics:
            for internal in ("dhash", "tone", "structure"):
                metrics.pop(internal, None)
        positioned += int("latitude" in photo["metadata"] and "longitude" in photo["metadata"])
        critical += int(any(flag["status"] == "critical" for flag in photo["flags"]))
        warnings += int(any(flag["status"] == "warning" for flag in photo["flags"]))
        metadata_warnings += int(bool(photo["metadataWarnings"]))
    if job["status"] != "completed" or not photos:
        outcome = "incomplete"
    elif critical:
        outcome = "review_for_reacquisition"
    elif warnings or metadata_warnings:
        outcome = "warnings"
    else:
        outcome = "no_issues_detected"
    return {
        "schema": SCHEMA, "schemaVersion": SCHEMA_VERSION,
        "engine": {"version": VERSION, "module": module},
        "acquisition": {"id": job["id"], "createdAt": job["created_at"], "status": job["status"],
                        "intendedFileCount": job["total"], "missionRef": None},
        "summary": {"outcome": outcome, "photos": len(photos), "positioned": positioned,
                    "photosWithWarnings": warnings, "photosWithCriticalIssues": critical,
                    "photosWithMetadataWarnings": metadata_warnings},
        "geometry": {"positions": "regular" if positioned == len(photos) and positioned else "not_checked",
                     "footprints": "not_checked", "coverage": "not_checked", "gsd": "not_checked",
                     "overlap": "not_checked", "controlPoints": "not_checked", "plannedShots": "not_checked",
                     "theoreticalMotionBlur": "not_checked"},
        "photos": photos,
    }


def csv_cell(value):
    if isinstance(value, str) and (value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@"))):
        return "'" + value
    return value


def write_report(report, destination):
    path = Path(destination)
    extension = path.suffix.lower()
    if extension not in {".json", ".csv"} or path.exists():
        raise ValueError("Scegli un nuovo file con estensione .json o .csv.")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig" if extension == ".csv" else "utf-8",
                                     newline="", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            if extension == ".json":
                json.dump(report, handle, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                handle.write("\n")
            else:
                headers = ["id", "name", "bytes", "format", "sha256", "integrity", "capturedAt", "cameraModel", "droneModel",
                           "widthPx", "heightPx", "latitude", "longitude", "gpsAltitudeM", "absoluteAltitudeM", "relativeAltitudeM",
                           "exposureS", "sharpness", "detailFraction", "darkFraction", "brightFraction", "flags", "metadataWarnings"]
                writer = csv.DictWriter(handle, fieldnames=headers)
                writer.writeheader()
                for photo in report["photos"]:
                    values = {**photo, **{key: item["value"] for key, item in photo["metadata"].items()}, **(photo["metrics"] or {})}
                    values["flags"] = ",".join(flag["code"] for flag in photo["flags"])
                    values["metadataWarnings"] = ",".join(photo["metadataWarnings"])
                    writer.writerow({key: csv_cell(values.get(key)) for key in headers})
            handle.close()
            if os.name == "nt":
                temporary.rename(path)
            else:
                os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
