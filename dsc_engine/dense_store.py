"""Local, opt-in densification of a completed Reconstruction Check model."""

import json
import tempfile
import uuid
import zipfile
from pathlib import Path
from time import perf_counter, process_time

from . import Cancelled, check_cancel, dense
from .advanced_store import ID, encode, now
from .reconstruction_store import read_json, stage_image, write_json


class DenseStore:
    def __init__(self, engine):
        self.engine = engine
        self.root = engine.database.parent / "dense-reconstruction-v1"
        with engine.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS dense_runs (
                    id TEXT PRIMARY KEY, anchor TEXT NOT NULL, sparse TEXT NOT NULL, model INTEGER NOT NULL,
                    config TEXT NOT NULL, status TEXT NOT NULL, created TEXT NOT NULL,
                    updated TEXT NOT NULL, progress TEXT NOT NULL, error TEXT
                );
                CREATE INDEX IF NOT EXISTS dense_anchor ON dense_runs(anchor, created);
            """)

    @staticmethod
    def interrupt(db):
        db.execute("UPDATE dense_runs SET status='interrupted', updated=? WHERE status IN ('queued','running')", (now(),))

    def capability(self):
        return dense.capability(self.engine.database.parent)

    def start(self, anchor, owner, body):
        available = self.capability()
        if not available["available"]:
            raise RuntimeError(available["reason"])
        sparse, model = body.get("sparse"), body.get("model")
        images = body.get("images", [])
        profile, threads = body.get("profile", "preview"), body.get("threads", 2)
        if not isinstance(sparse, str) or not ID.fullmatch(sparse) or type(model) is not int or model < 0:
            raise ValueError("Seleziona un modello sparso.")
        if not isinstance(profile, str) or profile not in dense.PROFILES or type(threads) is not int or not 1 <= threads <= 2:
            raise ValueError("Profilo o numero di thread non valido.")
        if not isinstance(images, list) or len(images) > dense.PROFILES[profile]["images"] or any(
            type(image) is not int or image <= 0 for image in images
        ):
            raise ValueError("Selezione delle immagini non valida.")
        item = self.engine.reconstruction.get(sparse, anchor)
        if item["status"] != "completed" or any(not self.engine.owns(job, owner) for job in item["sources"]):
            raise FileNotFoundError("Ricostruzione non disponibile.")
        self.engine.reconstruction.artifact(item, f"models/{model}/cameras.bin")
        config = dense.PROFILES[profile] | {"profile": profile, "threads": threads, "selection": images}
        run, stamp = str(uuid.uuid4()), now()
        with self.engine.connect() as db:
            db.execute("INSERT INTO dense_runs VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, '{}', NULL)",
                       (run, anchor, sparse, model, encode(config), stamp, stamp))
        return run

    @staticmethod
    def _row(row):
        return dict(row) | {"config": json.loads(row["config"]), "progress": json.loads(row["progress"])}

    def get(self, run, anchor=None):
        with self.engine.connect() as db:
            row = db.execute("SELECT * FROM dense_runs WHERE id=?", (run,)).fetchone()
        if row is None or anchor is not None and row["anchor"] != anchor:
            raise FileNotFoundError
        return self._row(row)

    def list(self, anchor):
        with self.engine.connect() as db:
            return [self._row(row) for row in db.execute(
                "SELECT * FROM dense_runs WHERE anchor=? ORDER BY created DESC LIMIT 100", (anchor,))]

    def update(self, run, status, progress, error=None):
        with self.engine.connect() as db:
            db.execute("UPDATE dense_runs SET status=?, updated=?, progress=?, error=? WHERE id=?",
                       (status, now(), encode(progress), error, run))

    def artifact(self, item, name):
        if item["status"] != "completed":
            raise FileNotFoundError
        path = self.root / item["id"] / name
        if not path.is_file():
            raise FileNotFoundError
        return path

    def report(self, item):
        return item | read_json(self.artifact(item, "report.json")) if item["status"] == "completed" else item

    def run(self, run, stop):
        import cv2
        import numpy as np
        import pycolmap
        from PIL import Image

        with self.engine.worker_lock():
            item = self.get(run)
            if item["status"] == "completed":
                return
            start = perf_counter()
            cpu_start = process_time()
            clock = start
            current = None
            last = {}
            durations = {}
            memory_start = dense.memory()[1]
            config = item["config"]
            original_threads = cv2.getNumThreads()
            restore_priority = dense.background_priority()

            def progress(phase, completed=None, total=None):
                nonlocal clock, current, last
                check_cancel(stop)
                tick = perf_counter()
                if phase != current:
                    if current:
                        durations[current] = round(tick - clock, 3)
                    clock, current = tick, phase
                available = dense.memory()[1]
                if available is not None and available < 512 * 1024**2:
                    raise ValueError("Elaborazione fermata per memoria insufficiente.")
                last = {"phase": phase, "completed": completed, "total": total,
                        "seconds": round(tick - start, 2), "ramAvailableBytes": available}
                self.update(run, "running", last)

            try:
                options = self.capability()
                if not options["available"]:
                    raise ValueError(options["reason"])
                required = {"preview": 2, "standard": 3, "detail": 6}[config["profile"]] * 1024**3
                if options["ramAvailableBytes"] < required:
                    raise ValueError(f"Il profilo richiede almeno {required // 1024**3} GiB di RAM disponibile.")
                cv2.setNumThreads(config["threads"])
                self.root.mkdir(exist_ok=True)
                progress("preparation")
                sparse = self.engine.reconstruction.get(item["sparse"], item["anchor"])
                report_file = self.engine.reconstruction.artifact(sparse, "report.json")
                report = self.engine.reconstruction.report(sparse)
                model_path = report_file.parent / "models" / str(item["model"])
                model = pycolmap.Reconstruction(model_path)
                sparse_model = next(m for m in report["models"] if m["id"] == item["model"])
                native_frames = sparse_model["references"]
                # The input manifest binds staged COLMAP names to original Quick Check hashes.
                photos = {(entry["source"], entry["id"]): entry for entry in report["photos"] if entry.get("sha256")}
                inputs = {}
                for source in sparse["sources"]:
                    for row in self.engine.reconstruction.catalog_rows(source):
                        data = json.loads(row["data"])
                        inputs[(source, data["id"])] = (row["path"], data)
                cameras = {camera["imageId"]: camera for camera in sparse_model["cameras"]}
                neighborhood, tracks = dense.select_views(model, config["selection"], config["images"], config["views"])
                work = Path(tempfile.mkdtemp(prefix="work-", dir=self.root))
                try:
                    maps = work / "depth"
                    maps.mkdir()
                    views, manifest, depth_maps = {}, [], []
                    for count, (image_id, neighbors) in enumerate(neighborhood.items(), 1):
                        if not neighbors:
                            continue
                        progress("undistortion", count - 1, len(neighborhood))
                        camera = cameras[image_id]
                        key = (camera["source"], camera["photo"])
                        path, data = inputs[key]
                        original, stamp = self.engine.photo_input(key[0], key[1], path)
                        if data.get("sha256") != photos[key]["sha256"]:
                            raise ValueError("L'hash dell'originale è cambiato dopo Reconstruction Check.")
                        target = work / "prepared.jpg"
                        _, orientation, preparation = stage_image(original, stamp, data, target, stop, link_original=False)
                        points = np.asarray([model.point3D(track).xyz for track in tracks[image_id]])
                        view = dense.prepare(model.image(image_id), target, config["side"], points, neighbors)
                        target.unlink()
                        views[image_id] = view
                        manifest.append({"imageId": image_id, "photo": key[1], "source": key[0], "name": data["name"],
                                         "sha256": data["sha256"], "exifOrientation": orientation, "preparation": preparation,
                                         "sources": neighbors, "size": list(view.rgb.shape[:2][::-1]), "intrinsics": view.k.tolist(),
                                         "worldToCamera": camera["worldToCamera"], "depthRangeNative": list(view.depth_range)})
                    for number, (image_id, view) in enumerate(views.items(), 1):
                        progress("depth", number - 1, len(views))
                        sources = [views[j] for j in view.neighbors if j in views]
                        if not sources:
                            continue
                        depth = dense.depth_map(view, sources, config["planes"], stop)
                        np.save(maps / f"{image_id}.npy", depth, allow_pickle=False)
                        valid = depth > 0
                        count = int(valid.sum())
                        keep = depth[valid]
                        low, high = map(float, np.quantile(keep, [.02, .98])) if count else (0., 0.)
                        scaled = np.where(valid, np.clip((depth - low) / max(high - low, 1e-8), 0, 1) * 255, 0).astype(np.uint8)
                        palette = cv2.cvtColor(cv2.applyColorMap(scaled, cv2.COLORMAP_TURBO), cv2.COLOR_BGR2RGB)
                        palette[~valid] = 0
                        Image.fromarray(palette).save(maps / f"{image_id}.png")
                        depth_maps.append({"imageId": image_id, "validPixels": count, "displayRangeNative": [low, high]})
                    valid_views = {i: view for i, view in views.items() if (maps / f"{i}.npy").exists()}
                    points, colors, support, voxel = dense.fuse(maps, valid_views, stop, progress)
                    progress("export")
                    dense.write_ply(work / "dense.ply", points, colors, support)
                    pick = np.linspace(0, len(points) - 1, min(len(points), dense.VIEW_LIMIT), dtype=int)
                    # Interleaved float32, read by the browser as a bounded binary buffer.
                    np.column_stack((points[pick], colors[pick], support[pick])).astype("<f4").tofile(work / "cloud.bin")
                    write_json(work / "images.json", manifest)
                    from .reconstruction_worker import peak_memory

                    result = {"schema": "dsc.field-check.dense", "schemaVersion": 1,
                              "backend": {"id": "dsc-plane-sweep-cpu", "version": 1, "opencv": cv2.__version__, "pycolmap": pycolmap.__version__},
                              "points": len(points), "samplePoints": len(pick), "sparsePoints": sparse_model["points"],
                              "images": len(manifest), "maps": depth_maps, "voxelNative": voxel,
                              "boundsNative": [points.min(axis=0).tolist(), points.max(axis=0).tolist()],
                              "viewSupport": [int(support.min()), int(support.max())], "reference": "native-sfm",
                              "references": native_frames, "settings": config, "hardware": options,
                              "elapsedSeconds": round(perf_counter() - start, 2), "phaseSeconds": durations,
                              "ramAvailableBeforeBytes": memory_start, "peakProcessRamBytes": peak_memory(),
                              "cpuProcessSeconds": round(process_time() - cpu_start, 2)}
                    write_json(work / "report.json", result)
                    with zipfile.ZipFile(work / "dense.zip", "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
                        for artifact in [work / "report.json", work / "images.json", work / "dense.ply", *sorted(maps.iterdir())]:
                            check_cancel(stop)
                            archive.write(artifact, artifact.relative_to(work))
                    check_cancel(stop)
                    destination = self.root / run
                    if not destination.exists():
                        work.rename(destination)
                    self.update(run, "completed", {"phase": "complete", "seconds": result["elapsedSeconds"],
                                                     "savedBytes": sum(p.stat().st_size for p in destination.rglob("*") if p.is_file())})
                finally:
                    if work.exists():
                        import shutil
                        shutil.rmtree(work)
            except Cancelled:
                self.update(run, "cancelled", last)
            except Exception as error:
                friendly = str(error) if isinstance(error, ValueError) else type(error).__name__
                self.update(run, "failed", last, friendly)
                raise
            finally:
                cv2.setNumThreads(original_threads)
                restore_priority()
