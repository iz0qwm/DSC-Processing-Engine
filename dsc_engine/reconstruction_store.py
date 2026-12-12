"""Local Reconstruction Check jobs and immutable results."""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from time import perf_counter

from PIL import Image, ImageOps

from . import Cancelled, check_cancel, reconstruction as R, reconstruction_reference as frames
from .advanced_store import ID, encode, now
from .quick_check import MAX_IMAGE_PIXELS


def write_json(path, data):
    part = path.with_suffix(".tmp")
    part.write_text(encode(data), encoding="utf-8")
    part.replace(path)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def feature_counter(path, progress):
    if progress.get("groups") != 1 or progress.get("phase") != "features":
        return
    with path.open("rb") as log:
        log.seek(max(0, log.seek(0, 2) - 8192))
        matches = re.findall(rb"Processed file \[(\d+)/(\d+)\]", log.read())
    if matches:
        completed, total = map(int, matches[-1])
        if total == progress.get("total") and 0 <= completed <= total:
            progress["completed"] = completed


def transient_checkpoint(error):
    primary = getattr(error, "sqlite_errorcode", 0) & 255
    return primary in {sqlite3.SQLITE_IOERR, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}


def stage_image(path, stamp, photo, target, stop, *, link_original=True):
    """Verify the original bytes and stage the same pixel orientation used by the mapper."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        expected = tuple(map(int, stamp.split(":")))
        before = os.fstat(source.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ino) != (expected[0], expected[1], expected[3]):
            raise FileNotFoundError
        while chunk := source.read(1024 * 1024):
            check_cancel(stop)
            digest.update(chunk)
        if digest.hexdigest() != photo["sha256"]:
            raise ValueError("Hash Quick Check diverso.")
        source.seek(0)
        with Image.open(source, formats=["JPEG"]) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise ValueError("Dimensioni non supportate.")
            image.seek(0)
            orientation = image.getexif().get(274, 1)
            orientation = orientation if orientation in range(1, 9) else 1
            if image.format == "JPEG" and orientation == 1 and image.mode == "RGB":
                size = image.size
                preparation = None
                if link_original:
                    try:
                        os.link(path, target)
                        preparation = "hardlink"
                    except OSError:
                        pass
                if preparation is None:
                    source.seek(0)
                    with target.open("xb") as output:
                        shutil.copyfileobj(source, output, length=1024 * 1024)
                    preparation = "jpeg-copy"
            else:
                corrected = ImageOps.exif_transpose(image).convert("RGB")
                size = corrected.size
                corrected.save(target, "JPEG", quality=97, subsampling=0)
                preparation = "primary-frame-rendered"
        after = path.stat()
        if (after.st_size, after.st_mtime_ns, after.st_ino) != (expected[0], expected[1], expected[3]):
            raise FileNotFoundError
    return size, orientation, preparation


class ReconstructionStore:
    def __init__(self, engine):
        self.engine = engine
        self.root = engine.database.parent / "reconstruction-v1"
        with engine.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS reconstruction_runs (
                    id TEXT PRIMARY KEY, anchor TEXT NOT NULL, sources TEXT NOT NULL, config TEXT NOT NULL,
                    status TEXT NOT NULL, phase TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
                    progress TEXT NOT NULL, error TEXT
                );
                CREATE INDEX IF NOT EXISTS reconstruction_anchor ON reconstruction_runs(anchor, created);
            """)

    @staticmethod
    def interrupt(db):
        db.execute("UPDATE reconstruction_runs SET status='interrupted', updated=? WHERE status IN ('queued','running')", (now(),))

    def selection(self, anchor, owner, body):
        sources = body.get("sources", [])
        exclude = body.get("excluded", [])
        advanced = body.get("advancedRun")
        optical = body.get("optical", {})
        for values, limit in ((sources, 11), (exclude, 30000)):
            if not isinstance(values, list) or len(values) > limit or any(
                not isinstance(item, str) or not ID.fullmatch(item) for item in values
            ):
                raise ValueError("Selezione non valida.")
        sources = list(dict.fromkeys([anchor, *sources]))
        for source in sources:
            if not self.engine.owns(source, owner) or self.engine.get(source)["status"] != "completed":
                raise ValueError("Una delle acquisizioni non è disponibile o non ha completato Quick Check.")
        if not isinstance(optical, dict) or not set(optical) <= set(sources):
            raise ValueError("Profili ottici non validi.")
        for profile in optical.values():
            if not isinstance(profile, dict) or profile.keys() != {"id", "source", "focalPerWidth"} or (
                not isinstance(profile["id"], str) or not 1 <= len(profile["id"]) <= 128 or
                any(ord(char) < 32 for char in profile["id"]) or profile["source"] not in ("dsc-catalog", "operator-profile") or
                not R.number(profile["focalPerWidth"], .1, 10)
            ):
                raise ValueError("Profilo ottico non valido.")
        if advanced is not None:
            if not isinstance(advanced, str) or not ID.fullmatch(advanced):
                raise ValueError("Analisi Advanced Check non valida.")
            item = self.engine.advanced.get(advanced, anchor)
            if item["status"] != "completed" or not set(json.loads(item["sources"])) <= set(sources):
                raise ValueError("Analisi Advanced Check non disponibile per queste acquisizioni.")
        config = {"module": R.configure(body.get("preset", "rapid")), "excluded": sorted(set(exclude)), "optical": optical,
                  "advancedRun": advanced}
        return sources, config

    def start(self, anchor, owner, body):
        if not R.available():
            raise RuntimeError("PyCOLMAP non disponibile.")
        sources, config = self.selection(anchor, owner, body)
        run, stamp = str(uuid.uuid4()), now()
        with self.engine.connect() as db:
            db.execute("INSERT INTO reconstruction_runs VALUES (?, ?, ?, ?, 'queued', 'inventory', ?, ?, '{}', NULL)",
                       (run, anchor, encode(sources), encode(config), stamp, stamp))
        return run

    def catalog_rows(self, source):
        with self.engine.connect() as db:
            return db.execute("SELECT path, data FROM job_items WHERE job_id=? ORDER BY path LIMIT 30001", (source,)).fetchall()

    def candidate_pairs(self, images, config):
        edges = []
        if config["advancedRun"]:
            with self.engine.connect() as db:
                edges = db.execute("SELECT a,b FROM advanced_edges WHERE run=? AND data IS NOT NULL", (config["advancedRun"],)).fetchall()
        pairs, reused, added = R.matching_pairs(images, config["module"], edges)
        return pairs, {"total": len(pairs), "native": len(pairs) - added, "fromAdvanced": reused,
                       "additionalFromAdvanced": added, "duplicatesRemoved": reused - added}

    def preview(self, anchor, owner, body):
        sources, config = self.selection(anchor, owner, body)
        excluded = set(config["excluded"])
        slots, totals, seen = [], [], set()
        for source in sources:
            photos = self.catalog_rows(source)
            summary = {"id": source, "title": self.engine.title(source), "total": len(photos),
                       "excluded": [], "unavailable": 0, "duplicates": 0, "included": 0}
            totals.append(summary)
            if sum(item["total"] for item in totals) > 30000:
                raise ValueError("Troppe fotografie.")
            for row in photos:
                photo = json.loads(row["data"])
                photo_id = photo["id"]
                if photo_id in excluded:
                    summary["excluded"].append(photo["name"])
                    continue
                digest = photo.get("sha256")
                if photo["integrity"] != "ok" or not digest:
                    summary["unavailable"] += 1
                    continue
                try:
                    self.engine.photo_input(source, photo_id, row["path"])
                except OSError:
                    summary["unavailable"] += 1
                    continue
                if digest in seen:
                    summary["duplicates"] += 1
                    continue
                if len(slots) == R.MAX_PHOTOS:
                    raise ValueError("Troppe fotografie utilizzabili.")
                seen.add(digest)
                slots.append({"id": photo_id, "source": source, "file": f"{source}-{photo_id}.jpg", "gps": R.gps(photo)})
                summary["included"] += 1
        compatible = [run for run in self.engine.advanced.list(anchor) if run["status"] == "completed" and
                      set(run["sources"]) <= set(sources)]
        return {"sources": totals, "pairCounts": self.candidate_pairs(slots, config)[1], "advanced": compatible,
                "profile": config["module"]["preset"]}

    def get(self, run, anchor=None):
        with self.engine.connect() as db:
            row = db.execute("SELECT * FROM reconstruction_runs WHERE id=?", (run,)).fetchone()
        if row is None or anchor is not None and row["anchor"] != anchor:
            raise FileNotFoundError
        return self.public(row)

    @staticmethod
    def public(row):
        return {key: row[key] for key in ("id", "anchor", "status", "phase", "created", "updated", "error")} | {
            "sources": json.loads(row["sources"]), "config": json.loads(row["config"]),
            "progress": json.loads(row["progress"])}

    def list(self, anchor):
        with self.engine.connect() as db:
            return [self.public(row) for row in db.execute(
                "SELECT * FROM reconstruction_runs WHERE anchor=? ORDER BY rowid DESC LIMIT 50", (anchor,))]

    def update(self, run, status, phase, progress, error=None):
        with self.engine.connect() as db:
            db.execute("UPDATE reconstruction_runs SET status=?, phase=?, updated=?, progress=?, error=? WHERE id=?",
                       (status, phase, now(), encode(progress), error, run))

    def _inventory(self, item, images, stop):
        excluded = set(item["config"]["excluded"])
        manifest, prepared, seen = [], [], {}
        self.update(item["id"], "running", "inventory", {})
        for job in item["sources"]:
            for row in self.catalog_rows(job):
                check_cancel(stop)
                photo = json.loads(row["data"])
                entry = {"id": photo["id"], "source": job, "name": photo["name"], "sha256": photo.get("sha256"),
                         "gps": R.gps(photo), "state": "selected"}
                manifest.append(entry)
                if len(manifest) > 30000:
                    raise ValueError("InventoryLimit")
                if not len(manifest) % 12:
                    self.update(item["id"], "running", "inventory", {"checked": len(manifest) - 1, "prepared": len(prepared)})
                digest = entry["sha256"]
                if photo["id"] in excluded:
                    entry["state"] = "excluded"
                    continue
                if photo["integrity"] != "ok" or not digest:
                    entry["state"] = "invalid"
                    continue
                if len(prepared) >= R.MAX_PHOTOS and digest not in seen:
                    raise ValueError("PhotoLimit")
                name = f"{job}-{photo['id']}.jpg"
                target = images / name
                try:
                    path, stamp = self.engine.photo_input(job, photo["id"], row["path"])
                    if digest in seen:
                        entry.update(state="duplicate", duplicateOf=seen[digest])
                        continue
                    size, orientation, method = stage_image(path, stamp, photo, target, stop)
                    entry.update(state="prepared", file=name, preparation=method,
                                 intrinsics=R.intrinsics(photo, size, orientation, item["config"].get("optical", {}).get(job)))
                    prepared.append(entry)
                    seen[digest] = photo["id"]
                except (OSError, ValueError, SyntaxError):
                    target.unlink(missing_ok=True)
                    entry["state"] = "changed-or-unavailable"
        return manifest, prepared

    def run(self, run, stop):
        with self.engine.worker_lock():
            item = self.get(run)
            if item["status"] == "completed":
                return
            ts, phase, progress = perf_counter(), "inventory", {}
            self.root.mkdir(exist_ok=True)
            try:
                with tempfile.TemporaryDirectory(dir=self.root, prefix=f"work-{run}-") as path_text:
                    work = Path(path_text)
                    images = work / "images"
                    images.mkdir()
                    manifest, prepared = self._inventory(item, images, stop)
                    pairs, pair_counts = self.candidate_pairs(prepared, item["config"])
                    output = work / "result"
                    output.mkdir()
                    module = item["config"]["module"]
                    threads = min(module["threads"], R.configure(module["preset"])["threads"])
                    worker_item = item | {"title": self.engine.title(item["anchor"]),
                                          "config": item["config"] | {"module": module | {"threads": threads}}}
                    write_json(work / "spec.json", {"item": worker_item,
                                                   "manifest": manifest, "pairs": pairs, "pairCounts": pair_counts,
                                                   "preparationSeconds": perf_counter() - ts})
                    command = [sys.executable, "--reconstruction-worker"] if getattr(sys, "frozen", False) else [
                        sys.executable, "-m", "dsc_engine.reconstruction_worker"]
                    phase = "features"
                    self.update(run, "running", phase, progress)
                    heartbeat, worker_update = 0., None
                    worker_env = os.environ | {"OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
                                               "OMP_NUM_THREADS": "1"}
                    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
                    with (work / "native.log").open("wb") as log, subprocess.Popen(
                        [*command, str(work)], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                        creationflags=flags, env=worker_env
                    ) as process:
                        try:
                            while process.poll() is None:
                                tick = perf_counter()
                                try:
                                    update = read_json(work / "progress.json")
                                except (OSError, ValueError):
                                    update = None
                                if update != worker_update or tick - heartbeat >= 2:
                                    worker_update = update
                                    progress = (update or {}) | {"elapsedSeconds": tick - ts}
                                    phase = progress.get("phase", phase)
                                    try:
                                        feature_counter(work / "native.log", progress)
                                    except OSError:
                                        pass
                                    try:
                                        self.update(run, "running", phase, progress)
                                    except sqlite3.OperationalError as error:
                                        if not transient_checkpoint(error):
                                            raise
                                    heartbeat = tick
                                if stop.wait(0.35):
                                    raise Cancelled
                        finally:
                            if process.poll() is None:
                                process.kill()
                    if process.returncode:
                        log_dir = self.root / "logs"
                        log_dir.mkdir(exist_ok=True)
                        (work / "native.log").replace(log_dir / f"{run}.log")
                        raise RuntimeError(f"NativeWorkerExit:{process.returncode}")
                    for entry in prepared:
                        if entry["preparation"] == "hardlink":
                            check_cancel(stop)
                            with (images / entry["file"]).open("rb") as shared:
                                if hashlib.file_digest(shared, "sha256").hexdigest() != entry["sha256"]:
                                    raise ValueError("SourceChangedDuringRun")
                    check_cancel(stop)
                    (work / "native.log").replace(output / "native.log")
                    destination = self.root / run
                    # The result directory is only exposed when the SQLite state commits.
                    if not destination.exists():
                        output.rename(destination)
                    saved_bytes = sum(file.stat().st_size for file in destination.rglob("*") if file.is_file())
                    final = {"seconds": perf_counter() - ts, "savedBytes": saved_bytes}
                    for attempt in range(3):
                        try:
                            self.update(run, "completed", "complete", final)
                            break
                        except sqlite3.OperationalError as error:
                            if attempt == 2 or not transient_checkpoint(error):
                                raise
                            check_cancel(stop)
                            stop.wait(.35)
            except Cancelled:
                self.update(run, "cancelled", phase, progress)
            except Exception as error:
                code = str(error) if str(error).startswith("NativeWorkerExit:") or str(error) in {
                    "InventoryLimit", "PhotoLimit", "SourceChangedDuringRun"} else type(error).__name__
                self.update(run, "failed", phase, progress, code)
                raise

    def report(self, item):
        if item["status"] == "completed":
            result = read_json(self.root / item["id"] / "report.json") | item
            with self.engine.connect() as db:
                pitches = {}
                for source in item["sources"]:
                    pitches.update(db.execute("""
                        SELECT json_extract(data, '$.id'), json_extract(data, '$.metadata.gimbalPitchDeg.value')
                        FROM job_items WHERE job_id=?
                    """, (source,)))
            for model in result.get("models", []):
                model["references"] = frames.references(model, pitches)
            result["title"] = self.engine.title(item["anchor"])
            return result
        return item

    def artifact(self, item, name):
        if item["status"] != "completed":
            raise FileNotFoundError
        path = self.root / item["id"] / name
        if not path.is_file():
            raise FileNotFoundError
        return path

    def point(self, item, model, point):
        path = self.artifact(item, "points.sqlite3")
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT data FROM points WHERE model=? AND id=?", (model, point)).fetchone()
        if not row:
            raise FileNotFoundError
        return json.loads(row[0])

    def observations(self, item, model, photo):
        path = self.artifact(item, "points.sqlite3")
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("""
                SELECT p.id, o.value FROM points AS p, json_each(p.data, '$.observations') AS o
                WHERE p.model=? AND json_extract(o.value, '$.photo')=? LIMIT 16001
            """, (model, photo)).fetchall()
        return {"points": [json.loads(value) | {"point": point} for point, value in rows[:16000]],
                "sampled": len(rows) > 16000}
