"""Isolated CPU worker. PyCOLMAP is imported only inside this process."""

import json
import platform
import sqlite3
import sys
import zipfile
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from time import perf_counter

import numpy as np

from . import reconstruction as R
from .reconstruction_export import camera_csv
from .reconstruction_store import read_json, write_json

VIEW_LIMIT = 90000
POINT_FORMAT = np.dtype([("xyz", "<f4", (3,)), ("id", "<u4"), ("rgba", "u1", (4,)),
                         ("observations", "<u2"), ("reserved", "<u2"), ("error", "<f4")])


def peak_memory():
    if sys.platform != "win32":
        import resource

        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(rss if sys.platform == "darwin" else rss * 1024)
    import ctypes as ct
    from ctypes import wintypes as W

    class Counters(ct.Structure):
        _fields_ = [("cb", W.DWORD), ("pageFaults", W.DWORD)] + [(name, ct.c_size_t) for name in (
            "peakWorkingSet", "workingSet", "peakPagedPool", "pagedPool", "peakNonPagedPool", "nonPagedPool",
            "pagefile", "peakPagefile")]

    process = ct.WinDLL("kernel32").GetCurrentProcess
    process.restype = W.HANDLE
    memory = ct.WinDLL("psapi").GetProcessMemoryInfo
    memory.argtypes = [W.HANDLE, ct.POINTER(Counters), W.DWORD]
    memory.restype = W.BOOL
    counters = Counters()
    counters.cb = ct.sizeof(counters)
    if memory(process(), ct.byref(counters), counters.cb):
        return counters.peakWorkingSet
    return None


def distribution(values):
    a = np.asarray(values, dtype=float)
    if not a.size:
        return None
    return {"count": int(a.size), "mean": float(a.mean()), "rms": float(np.sqrt(np.mean(a ** 2))),
            "median": float(np.median(a)), "p90": float(np.quantile(a, .9)),
            "p95": float(np.quantile(a, .95)), "max": float(a.max())}


def export_model(model_id, model, directory, prepared, points):
    model.update_point_3d_errors()
    native = directory / "models" / str(model_id)
    native.mkdir(parents=True)
    model.write_binary(native)
    model.export_PLY(native / "points-local.ply")
    cameras, observations, poses = {}, defaultdict(list), {}
    for image_id in model.reg_image_ids():
        image = model.image(image_id)
        entry = prepared[image.name]
        pose = image.cam_from_world()
        matrix = pose.rotation.matrix()
        cameras[image_id] = {"photo": entry["id"], "source": entry["source"], "name": entry["name"],
                             "imageId": int(image_id), "cameraId": int(image.camera_id),
                             "center": image.projection_center().tolist(), "direction": matrix[2].tolist(),
                             "up": (-matrix[1]).tolist(), "worldToCamera": {"matrix": matrix.tolist(),
                             "quaternionXyzw": pose.rotation.quat.tolist(), "translation": pose.translation.tolist()},
                             "intrinsics": {"initial": entry["intrinsics"], "optimized": image.camera.params.tolist()},
                             "gps": entry["gps"]}
        poses[image_id] = (image, image.camera, matrix, pose.translation)
    count = model.num_points3D()
    sample_indices = iter(np.linspace(0, count - 1, min(count, VIEW_LIMIT), dtype=int))
    sample_at = next(sample_indices, -1)
    cloud = np.zeros(min(count, VIEW_LIMIT), dtype=POINT_FORMAT)
    coords = np.empty((count, 3), dtype=float)
    sample_no = 0
    errors, tracks, rows = [], [], []
    for i, (point_id, point) in enumerate(model.points3D.items()):
        xyz = point.xyz
        coords[i] = xyz
        rgb = point.color.tolist()
        track, per_point_errors = [], []
        for element in point.track.elements:
            image_id, idx = element.image_id, element.point2D_idx
            image, camera, rot, translation = poses[image_id]
            uv = image.points2D[idx].xy
            projected = camera.img_from_cam(rot @ xyz + translation)
            err = float(np.linalg.norm(projected - uv)) if projected is not None else None
            if err is not None and np.isfinite(err):
                per_point_errors.append(err)
                observations[image_id].append(err)
            else:
                err = None
            track.append({"photo": cameras[image_id]["photo"], "source": cameras[image_id]["source"],
                          "name": image.name, "imageId": int(image_id), "xy": uv.tolist(),
                          "reprojected": projected.tolist() if err is not None else None, "errorPx": err})
        errors.extend(per_point_errors)
        tracks.append(len(track))
        mean = float(np.mean(per_point_errors)) if per_point_errors else None
        rows.append((model_id, i, json.dumps({"id": i, "nativeId": str(point_id), "xyz": xyz.tolist(),
                                             "rgb": rgb, "errorPx": mean, "observations": track},
                                            ensure_ascii=False, separators=(",", ":"), allow_nan=False)))
        if len(rows) == 1024:
            points.executemany("INSERT INTO points VALUES (?,?,?)", rows)
            rows.clear()
        if i == sample_at:
            cloud[sample_no] = (xyz, i, [*rgb, 255], min(65535, len(track)), 0, mean if mean is not None else np.nan)
            sample_no += 1
            sample_at = next(sample_indices, -1)
    points.executemany("INSERT INTO points VALUES (?,?,?)", rows)
    cloud.tofile(directory / f"cloud-{model_id}.bin")
    for image_id, camera in cameras.items():
        camera["points"] = int(poses[image_id][0].num_points3D)
        camera["reprojectionPx"] = distribution(observations[image_id])
    center = np.median(coords, axis=0)
    q05, q95 = np.quantile(coords, [.05, .95], axis=0)
    return {"id": model_id, "points": count, "displayedPoints": int(cloud.size), "observations": sum(tracks),
            "trackLength": distribution(tracks), "reprojectionPx": distribution(errors),
            "bounds": {"minimum": coords.min(axis=0).tolist(), "maximum": coords.max(axis=0).tolist(),
                       "center": center.tolist(), "p05": q05.tolist(), "p95": q95.tolist()},
            "cameras": list(cameras.values()), "reference": R.LOCAL_REFERENCE,
            "cameraReference": R.compare_gps(list(cameras.values()))}


def package(directory, report):
    write_json(directory / "report.json", report)
    write_json(directory / "reference.json", {"models": [{"id": m["id"], "reference": m["reference"],
                                                          "cameraReference": m["cameraReference"]} for m in report["models"]]})
    (directory / "cameras.csv").write_bytes(camera_csv(report["models"]))
    with zipfile.ZipFile(directory / "reconstruction.zip", "w", zipfile.ZIP_DEFLATED, compresslevel=3) as bundle:
        for file in ("report.json", "reference.json", "cameras.csv"):
            bundle.write(directory / file, file)
        if (directory / "models").exists():
            for file in sorted((directory / "models").rglob("*")):
                if file.is_file():
                    bundle.write(file, file.relative_to(directory))


def native_pipeline(work, spec, mark):
    import pycolmap as C

    if C.__version__ != R.BACKEND_VERSION:
        raise RuntimeError(f"Versione PyCOLMAP inattesa: {C.__version__}")
    settings = spec["item"]["config"]["module"]
    prepared = {img["file"]: img for img in spec["manifest"] if img["state"] == "prepared"}
    database, image_dir = work / "colmap.sqlite3", work / "images"
    backend = {"version": C.__version__, "cpu": platform.processor() or platform.machine(),
               "threads": settings["threads"], "device": "CPU", "gpu": None,
               "intrinsicsRefinement": ["focal"], "cameraModel": "SIMPLE_RADIAL"}
    if len(prepared) < 2 or not spec["pairs"]:
        return {}, backend, "insufficient-images"
    extraction = C.FeatureExtractionOptions()
    extraction.num_threads = settings["threads"]
    extraction.max_image_size = settings["maxImageSize"]
    extraction.use_gpu = False
    extraction.sift.max_num_features = settings["maxFeatures"]
    matching = C.FeatureMatchingOptions()
    matching.use_gpu = False
    matching.num_threads = settings["threads"]
    groups = defaultdict(list)
    for name, image in prepared.items():
        intrinsic = image["intrinsics"]
        keys = ("make", "camera", "lens", "focalMm", "equivalentMm", "size", "orientation", "model", "parameters")
        # Without camera identity, keep intrinsics independent.
        key = json.dumps([intrinsic[k] for k in keys] if intrinsic["camera"] else [name])
        groups[key].append(name)
    done = 0
    for names in groups.values():
        intr = prepared[names[0]]["intrinsics"]
        options = C.ImageReaderOptions(camera_model=intr["model"], camera_params=",".join(map(str, intr["parameters"])))
        mark("features", completed=done, total=len(prepared), groups=len(groups))
        C.extract_features(database, image_dir, names, camera_mode=C.CameraMode.SINGLE, reader_options=options,
                           extraction_options=extraction, device=C.Device.cpu)
        done += len(names)
    pair_file = work / "pairs.txt"
    pair_file.write_text("".join(f"{a} {b}\n" for a, b in spec["pairs"]), encoding="ascii")
    mark("matching-and-verification", candidates=len(spec["pairs"]))
    C.match_image_pairs(database, matching_options=matching, pairing_options=C.ImportedPairingOptions(match_list_path=pair_file),
                        device=C.Device.cpu)
    db = C.Database.open(database)
    try:
        backend["keypoints"] = db.num_keypoints()
        backend["databaseCameras"] = db.num_cameras()
    finally:
        db.close()
    # COLMAP writes a row even for failed two-view geometry and empty matches.
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as sqlite:
        backend["matchedPairs"] = sqlite.execute("SELECT COUNT(*) FROM matches WHERE rows>0").fetchone()[0]
        backend["geometryAttempts"] = sqlite.execute("SELECT COUNT(*) FROM two_view_geometries").fetchone()[0]
        backend["verifiedPairs"] = sqlite.execute(
            "SELECT COUNT(*) FROM two_view_geometries WHERE rows>0 AND config NOT IN (0,1)").fetchone()[0]
    if not backend["verifiedPairs"]:
        return {}, backend, "no-verified-pairs"
    opts = C.IncrementalPipelineOptions()
    opts.num_threads = settings["threads"]
    opts.multiple_models = True
    opts.min_model_size = 3
    opts.max_num_models = len(prepared) // 2
    opts.ba_refine_focal_length = True
    opts.ba_refine_principal_point = False
    opts.ba_refine_extra_params = False
    opts.ba_use_gpu = False
    # Mapping integrates local and global adjustment, triangulation, and filtering.
    sparse = work / "sparse"
    sparse.mkdir()
    mark("mapping")
    return C.incremental_mapping(database, image_dir, sparse, options=opts), backend, None


def main(path=None):
    work = Path(path or sys.argv[1])
    spec = read_json(work / "spec.json")
    directory = work / "result"
    phase_started = perf_counter()
    phase, phases = None, {"inventory": spec["preparationSeconds"]}

    def mark(next_phase, **details):
        nonlocal phase, phase_started
        now = perf_counter()
        if phase != next_phase:
            if phase is not None:
                phases[phase] = phases.get(phase, 0) + now - phase_started
            phase, phase_started = next_phase, now
        write_json(work / "progress.json", {"phase": phase, **details})

    mark("features")
    models, backend, outcome = native_pipeline(work, spec, mark)
    mark("export")
    manifest = spec["manifest"]
    prepared = {img["file"]: img for img in manifest if img["state"] == "prepared"}
    output_models, registered = [], defaultdict(list)
    with closing(sqlite3.connect(directory / "points.sqlite3")) as points, points:
        points.execute("CREATE TABLE points(model INTEGER, id INTEGER, data TEXT NOT NULL, PRIMARY KEY(model,id)) WITHOUT ROWID")
        for key, model in sorted(models.items()):
            if not model.num_points3D():
                continue
            summary = export_model(key, model, directory, prepared, points)
            output_models.append(summary)
            for camera in summary["cameras"]:
                registered[camera["photo"]].append(key)
    for entry in manifest:
        if entry["state"] == "prepared":
            entry["models"] = registered[entry["id"]]
            entry["state"] = "registered" if entry["models"] else "not-registered"
    counts = dict(Counter(entry["state"] for entry in manifest))
    output_models.sort(key=lambda model: (-len(model["cameras"]), -model["points"], model["id"]))
    shared = Counter(tuple(sorted(ids)) for ids in registered.values() if len(ids) > 1)
    overlaps = [{"models": list(ids), "sharedPhotos": count} for ids, count in sorted(shared.items())]
    comparisons = [m["cameraReference"]["type"] for m in output_models]
    outcome = outcome or ("not-initialized" if not output_models else "multiple-models" if len(output_models) > 1
                          else "partial" if counts.get("not-registered") else "registered")
    catalog = {key: value for key, value in spec["item"].items() if key not in {"status", "progress", "error", "phase"}}
    phases["export"] = perf_counter() - phase_started
    resources = {"peakWorkerRamBytes": peak_memory(), "workLogicalBytes": sum(
        file.stat().st_size for file in work.rglob("*") if file.is_file())}
    report = {**catalog, "schema": "dsc.field-check.reconstruction", "schemaVersion": 1, "backend": backend,
              "counts": counts, "pairCounts": spec["pairCounts"], "outcome": outcome, "models": output_models, "overlaps": overlaps,
              "photos": manifest, "seconds": phases, "references": comparisons, "resources": resources,
              "sample": {"format": "dsc-point-v1", "stride": POINT_FORMAT.itemsize, "limit": VIEW_LIMIT},
              "gcp": {"schemaVersion": 1, "observations": [], "usedInAdjustment": False}}
    package(directory, report)
    print(f"Finished {outcome}: {counts}", flush=True)


if __name__ == "__main__":
    main()
