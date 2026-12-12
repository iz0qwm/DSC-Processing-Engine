"""Local job orchestration and persistence for an allowlist of built-in modules."""

import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

from . import Cancelled, check_cancel, quick_check
from .advanced_store import AdvancedStore
from .reconstruction_store import ReconstructionStore
from .dense_store import DenseStore

MODULES = {quick_check.MODULE_ID: quick_check}
FINISHED = {"completed", "cancelled", "failed", "interrupted"}


class EngineBusy(RuntimeError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def file_stamp(path):
    try:
        stat = path.stat()
        return f"{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_ino}"
    except OSError:
        return None


def acquisition_title(folder, custom=None):
    if custom:
        return custom
    path = Path(folder) if folder else None
    name = path.name if path and path.is_absolute() else ""
    return name[:100] if name and name.isprintable() else None


class Engine:
    def __init__(self, data_directory):
        directory = Path(data_directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.database = directory / "jobs.sqlite3"
        self.lock_database = directory / "worker.sqlite3"
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, folder TEXT NOT NULL, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, status TEXT NOT NULL, module TEXT NOT NULL,
                    error TEXT, total INTEGER, processed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS job_items (
                    job_id TEXT NOT NULL REFERENCES jobs(id), path TEXT NOT NULL,
                    stamp TEXT, data TEXT NOT NULL, PRIMARY KEY (job_id, path)
                );
                CREATE TABLE IF NOT EXISTS job_context (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(id), owner TEXT NOT NULL,
                    scene TEXT, mission TEXT
                );
                CREATE TABLE IF NOT EXISTS job_names (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(id), title TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS job_attempts (
                    id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id), started TEXT NOT NULL,
                    ended TEXT, seconds REAL, analyzed INTEGER NOT NULL DEFAULT 0,
                    reused INTEGER NOT NULL DEFAULT 0, inventory_bytes INTEGER
                );
            """)
            if not any(row["name"] == "inventory_bytes" for row in db.execute("PRAGMA table_info(job_attempts)")):
                db.execute("ALTER TABLE job_attempts ADD COLUMN inventory_bytes INTEGER")
        self.advanced = AdvancedStore(self)
        self.reconstruction = ReconstructionStore(self)
        self.dense = DenseStore(self)
        try:
            with self.worker_lock(), self.connect() as db:
                db.execute("UPDATE jobs SET status='interrupted', updated_at=? WHERE status='running'", (now(),))
                self.advanced.interrupt(db)
                self.reconstruction.interrupt(db)
                self.dense.interrupt(db)
        except EngineBusy:
            pass

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    @contextmanager
    def worker_lock(self):
        # A separate database keeps the catalog readable while the worker holds its lock.
        with closing(sqlite3.connect(self.lock_database, timeout=0)) as lock:
            try:
                lock.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise EngineBusy("È già in corso un'elaborazione in un'altra finestra.") from error
                raise
            yield

    def create(self, folder, settings=None, *, module_id=quick_check.MODULE_ID, owner=None):
        folder = Path(folder).resolve(strict=True)
        if not folder.is_dir():
            raise ValueError("Selezionare una cartella locale.")
        if module_id not in MODULES:
            raise ValueError("Modulo di elaborazione non disponibile.")
        job_id, date = str(uuid.uuid4()), now()
        module = MODULES[module_id]
        descriptor = module.descriptor(module.configure(settings))
        with self.connect() as db:
            db.execute("INSERT INTO jobs (id, folder, created_at, updated_at, status, module) VALUES (?, ?, ?, ?, 'queued', ?)",
                       (job_id, str(folder), date, date, json.dumps(descriptor)))
            if owner is not None:
                db.execute("INSERT INTO job_context (job_id, owner) VALUES (?, ?)", (job_id, owner))
        return job_id

    @staticmethod
    def capabilities():
        return [module.descriptor(module.configure()) for module in MODULES.values()]

    def get(self, job_id):
        with self.connect() as db:
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                raise ValueError("Elaborazione sconosciuta.")
            return dict(job)

    def history(self):
        with self.connect() as db:
            return [dict(row) | {"title": acquisition_title(row["folder"], row["title"])} for row in db.execute("""
                SELECT jobs.*, title, owner FROM jobs
                LEFT JOIN job_names ON job_names.job_id=jobs.id
                LEFT JOIN job_context ON job_context.job_id=jobs.id
                ORDER BY updated_at DESC, jobs.rowid DESC
            """)]

    def owned_jobs(self, owner):
        with self.connect() as db:
            jobs = [dict(j) for j in db.execute("""
                SELECT id, created_at, updated_at, status, total, processed, error, title, folder
                FROM jobs JOIN job_context ON job_context.job_id=jobs.id
                LEFT JOIN job_names ON job_names.job_id=jobs.id
                WHERE owner=? ORDER BY updated_at DESC, jobs.rowid DESC LIMIT 200
            """, (owner,))]
        for job in jobs:
            job["title"] = acquisition_title(job.pop("folder"), job["title"])
        return jobs

    def adopt_standalone(self, job_id, owner):
        with self.connect() as db:
            return db.execute("""
                INSERT INTO job_context (job_id, owner)
                SELECT id, ? FROM jobs WHERE id=? AND status <> 'running'
                  AND NOT EXISTS (SELECT 1 FROM job_context WHERE job_id=jobs.id)
            """, (owner, job_id)).rowcount == 1

    def rename(self, job_id, title):
        if not isinstance(title, str):
            raise ValueError("Il nome deve contenere da 1 a 100 caratteri.")
        name = title.strip()
        if not 1 <= len(name) <= 100 or not name.isprintable():
            raise ValueError("Il nome deve contenere da 1 a 100 caratteri stampabili.")
        with self.connect() as db:
            db.execute("""
                INSERT INTO job_names (job_id, title) VALUES (?, ?)
                ON CONFLICT(job_id) DO UPDATE SET title=excluded.title
            """, (job_id, name))
        return name

    def title(self, job_id):
        with self.connect() as db:
            row = db.execute("SELECT folder,title FROM jobs LEFT JOIN job_names ON job_id=id WHERE id=?", (job_id,)).fetchone()
        return acquisition_title(row["folder"], row["title"]) if row else None

    def owns(self, job_id, owner):
        with self.connect() as db:
            return db.execute("SELECT 1 FROM job_context WHERE job_id=? AND owner=?", (job_id, owner)).fetchone() is not None

    def context(self, job_id):
        with self.connect() as db:
            row = db.execute("SELECT scene, mission FROM job_context WHERE job_id=?", (job_id,)).fetchone()
        return {key: json.loads(row[key]) if row and row[key] else None for key in ("scene", "mission")}

    def update_context(self, job_id, key, value):
        if key not in ("scene", "mission"):
            raise ValueError("Contesto sconosciuto.")
        with self.connect() as db:
            db.execute(f"UPDATE job_context SET {key}=? WHERE job_id=?", (json.dumps(value, allow_nan=False), job_id))

    def photo_input(self, job_id, photo_id, known_path=None):
        with self.connect() as db:
            row = db.execute("""
                SELECT folder, path, stamp FROM jobs JOIN job_items ON jobs.id=job_items.job_id
                WHERE jobs.id=? AND json_extract(data, '$.id')=? AND json_extract(data, '$.integrity')='ok'
            """ + (" AND path=?" if known_path is not None else ""),
                (job_id, photo_id, known_path) if known_path is not None else (job_id, photo_id)).fetchone()
        if row is None or not row["stamp"]:
            raise FileNotFoundError
        folder = Path(row["folder"])
        path = folder / row["path"]
        resolved = path.resolve(strict=True)
        if folder.resolve(strict=True) != folder or resolved != path or not resolved.is_relative_to(folder) or file_stamp(resolved) != row["stamp"]:
            raise FileNotFoundError
        return resolved, row["stamp"]

    def run(self, job_id, stop, progress=lambda *_: None):
        with self.worker_lock():
            job = self.get(job_id)
            if job["status"] == "completed":
                raise ValueError("Per rianalizzare una cartella completata, crea una nuova acquisizione.")
            prior_module = json.loads(job["module"])
            module = MODULES[prior_module["id"]]
            settings = module.configure(prior_module["settings"])
            descriptor = module.descriptor(settings)
            started, timer = now(), perf_counter()
            with self.connect() as db:
                db.execute("UPDATE jobs SET status='interrupted', updated_at=? WHERE status='running'", (now(),))
                if prior_module != descriptor:
                    db.execute("DELETE FROM job_items WHERE job_id=?", (job_id,))
                db.execute("UPDATE jobs SET status='running', total=NULL, processed=0, updated_at=?, module=?, error=NULL WHERE id=?",
                           (now(), json.dumps(descriptor), job_id))
                attempt = db.execute("INSERT INTO job_attempts (job_id, started) VALUES (?, ?)", (job_id, started)).lastrowid
            state, failure = "completed", None
            try:
                self._process(job, module, stop, progress, settings, attempt)
            except Cancelled:
                state = "cancelled"
            except Exception as error:
                state, failure = "failed", type(error).__name__
                raise
            finally:
                self._finish(job_id, state, failure, attempt=attempt, duration=perf_counter() - timer)
        return self.get(job_id)["status"]

    def _finish(self, job_id, status, error=None, *, attempt=None, duration=None):
        with self.connect() as db:
            ended = now()
            if attempt is not None:
                db.execute("UPDATE job_attempts SET ended=?, seconds=? WHERE id=?", (ended, duration, attempt))
            db.execute("UPDATE jobs SET status=?, error=?, updated_at=? WHERE id=?", (status, error, ended, job_id))

    def _process(self, job, module, stop, progress, settings, attempt):
        folder, job_id = Path(job["folder"]), job["id"]
        if not folder.is_dir():
            raise FileNotFoundError("La cartella selezionata non è disponibile.")
        progress(0, None, "Inventario")
        paths = {path.relative_to(folder).as_posix(): (path, file_stamp(path)) for path in module.input_files(folder, stop)}
        with self.connect() as db:
            cached = dict(db.execute("SELECT path, stamp FROM job_items WHERE job_id=?", (job_id,)))
            stale = [name for name, stamp in cached.items() if name not in paths or stamp is None or paths[name][1] != stamp]
            db.executemany("DELETE FROM job_items WHERE job_id=? AND path=?", ((job_id, name) for name in stale))
            db.execute("UPDATE jobs SET total=? WHERE id=?", (len(paths), job_id))
            inventory = [stamp for _, stamp in paths.values()]
            if all(inventory):
                db.execute("UPDATE job_attempts SET inventory_bytes=? WHERE id=?",
                           (sum(int(stamp.split(":", 1)[0]) for stamp in inventory), attempt))
        for name in stale:
            del cached[name]
        for index, (name, (path, _)) in enumerate(paths.items(), 1):
            check_cancel(stop)
            stamp = file_stamp(path)
            item = None
            if stamp is None or cached.get(name) != stamp:
                item = module.process_input(path, stop, settings)
                refreshed = file_stamp(path)
                if refreshed != stamp:
                    module.invalidate_input(item)
                    stamp = None
                item["id"] = str(uuid.uuid4())
            check_cancel(stop)
            with self.connect() as db:
                if item is not None:
                    db.execute("INSERT OR REPLACE INTO job_items VALUES (?, ?, ?, ?)", (job_id, name, stamp, json.dumps(item)))
                db.execute("UPDATE jobs SET processed=? WHERE id=?", (index, job_id))
                db.execute("UPDATE job_attempts SET analyzed=analyzed+?, reused=reused+? WHERE id=?",
                           (int(item is not None), int(item is None), attempt))
            progress(index, len(paths), path.name)
        check_cancel(stop)

    def report(self, job_id):
        # Read status and rows in one snapshot, including while another process resumes the job.
        with self.connect() as db:
            db.execute("BEGIN")
            job = db.execute("SELECT jobs.*, title FROM jobs LEFT JOIN job_names ON job_id=id WHERE id=?", (job_id,)).fetchone()
            if job is None or job["status"] not in FINISHED:
                raise ValueError("Il rapporto è disponibile a elaborazione ferma.")
            items = [json.loads(row[0]) for row in db.execute("SELECT data FROM job_items WHERE job_id=? ORDER BY path", (job_id,))]
            attempts = list(db.execute("SELECT * FROM job_attempts WHERE job_id=? ORDER BY id", (job_id,)))
        module = MODULES[json.loads(job["module"])["id"]]
        report = module.build_report(job, items)
        report["acquisition"].update(title=acquisition_title(job["folder"], job["title"]), dateType="imported")
        if attempts:
            latest = attempts[-1]
            effective = sum(a["seconds"] or 0 for a in attempts)
            analyzed = sum(a["analyzed"] for a in attempts)
            end = latest["ended"]
            elapsed = max(0, (datetime.fromisoformat(end) - datetime.fromisoformat(attempts[0]["started"])).total_seconds()) if end else None
            metrics = [item["metrics"] for item in items if item.get("metrics")]
            sizes = sorted({(m["analysisWidthPx"], m["analysisHeightPx"]) for m in metrics})
            report["performance"] = {
                "startedAt": attempts[0]["started"], "completedAt": end if job["status"] == "completed" else None,
                "lastEndedAt": end, "activeSeconds": round(effective, 3), "wallSeconds": elapsed,
                "timingComplete": all(a["seconds"] is not None for a in attempts),
                "processingOperations": analyzed, "analyzedLastAttempt": latest["analyzed"], "reusedLastAttempt": latest["reused"],
                "unprocessedLastAttempt": None if job["total"] is None else max(0, job["total"] - job["processed"]),
                "unusable": sum(item.get("integrity") != "ok" for item in items),
                "totalFileBytes": latest["inventory_bytes"],
                "processedFileBytes": sum(item.get("bytes") or 0 for item in items),
                "secondsPerPhoto": round(effective / analyzed, 4) if analyzed else None,
                "photosPerSecond": round(analyzed / effective, 3) if effective > 0 else None,
                "analysisResolutions": [list(size) for size in sizes],
            }
        return report
