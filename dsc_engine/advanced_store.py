"""SQLite checkpoints for independently versioned Advanced Check runs."""

import json
import re
import uuid
import zlib
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
from time import perf_counter

from . import Cancelled, advanced as A, check_cancel

ID = re.compile(r"[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}")
CACHE_BYTES = 512 * 1024 * 1024


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def encode(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


class AdvancedStore:
    def __init__(self, engine):
        self.engine = engine
        with engine.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS advanced_runs (
                    id TEXT PRIMARY KEY, anchor TEXT NOT NULL, sources TEXT NOT NULL, configuration TEXT NOT NULL,
                    boxes TEXT NOT NULL, status TEXT NOT NULL, phase TEXT NOT NULL, done INTEGER NOT NULL,
                    total INTEGER NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL, error TEXT, timing TEXT
                );
                CREATE INDEX IF NOT EXISTS advanced_runs_anchor ON advanced_runs(anchor, created);
                CREATE TABLE IF NOT EXISTS advanced_nodes (
                    run TEXT NOT NULL, id TEXT NOT NULL, source TEXT NOT NULL, feature TEXT, data TEXT NOT NULL,
                    PRIMARY KEY (run, id)
                );
                CREATE TABLE IF NOT EXISTS advanced_edges (
                    run TEXT NOT NULL, a TEXT NOT NULL, b TEXT NOT NULL, reasons TEXT NOT NULL, match TEXT, data TEXT,
                    PRIMARY KEY (run, a, b)
                );
                CREATE TABLE IF NOT EXISTS advanced_features (key TEXT PRIMARY KEY, info TEXT NOT NULL, blob BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS advanced_matches (key TEXT PRIMARY KEY, info TEXT NOT NULL, blob BLOB NOT NULL);
            """)

    def interrupt(self, db):
        db.execute("UPDATE advanced_runs SET status='interrupted', updated=? WHERE status='running'", (now(),))

    def start(self, anchor, owner, body):
        if not A.available():
            raise RuntimeError("Advanced Check richiede OpenCV con ORB, SIFT e USAC.")
        sources = body.get("sources", [])
        if not isinstance(sources, list) or len(sources) > 11 or not all(isinstance(s, str) and ID.fullmatch(s) for s in sources):
            raise ValueError("Acquisizioni non valide.")
        sources = list(dict.fromkeys([anchor, *sources]))
        for job in sources:
            if not self.engine.owns(job, owner) or self.engine.get(job)["status"] != "completed":
                raise ValueError("Una delle acquisizioni selezionate non è disponibile o non ha completato Quick Check.")
        settings = A.configure(body.get("preset", "rapid"), sequence=body.get("sequence"), radius_m=body.get("radiusM"))
        hints = body.get("footprints", {})
        if not isinstance(hints, dict) or len(hints) > A.MAX_PHOTOS or not all(
            ID.fullmatch(key) and isinstance(v, list) and len(v) == 4 and
            all(type(n) in (float, int) and -25000 <= n <= 25000 for n in v) and v[0] <= v[2] and v[1] <= v[3] for key, v in hints.items()
        ):
            raise ValueError("Impronte Advanced Check non valide.")
        run = str(uuid.uuid4())
        stamp = now()
        with self.engine.connect() as db:
            db.execute("INSERT INTO advanced_runs VALUES (?, ?, ?, ?, ?, 'queued', 'inventory', 0, 0, ?, ?, NULL, NULL)",
                       (run, anchor, encode(sources), encode(A.descriptor(settings)), encode(hints), stamp, stamp))
        return run

    def get(self, run, anchor=None):
        with self.engine.connect() as db:
            row = db.execute("SELECT * FROM advanced_runs WHERE id=?", (run,)).fetchone()
            if not row or anchor is not None and row["anchor"] != anchor:
                raise FileNotFoundError
            return dict(row)

    def list(self, anchor):
        with self.engine.connect() as db:
            return [self.public(row) for row in db.execute("SELECT * FROM advanced_runs WHERE anchor=? ORDER BY rowid DESC LIMIT 50", (anchor,))]

    @staticmethod
    def public(row):
        return {key: row[key] for key in ("id", "status", "phase", "done", "total", "created", "updated", "error")} | {
            "sources": json.loads(row["sources"]), "module": json.loads(row["configuration"]),
            "timing": json.loads(row["timing"]) if row["timing"] else None}

    def _update(self, run, status, phase, done, total, timing, error=None):
        with self.engine.connect() as db:
            db.execute("UPDATE advanced_runs SET status=?, phase=?, done=?, total=?, updated=?, timing=?, error=? WHERE id=?",
                       (status, phase, done, total, now(), encode(timing), error, run))

    def _inventory(self, sources):
        nodes = []
        with self.engine.connect() as db:
            for job in sources:
                for row in db.execute("SELECT path, data FROM job_items WHERE job_id=? ORDER BY path", (job,)):
                    if len(nodes) >= A.MAX_PHOTOS:
                        raise ValueError(f"Sono analizzabili fino a {A.MAX_PHOTOS} fotografie per esecuzione.")
                    photo = json.loads(row["data"])
                    lon, lat = (A.value(photo, name) for name in ("longitude", "latitude"))
                    valid_geo = isinstance(lon, (int, float)) and isinstance(lat, (int, float)) and -180 <= lon <= 180 and -90 <= lat <= 90
                    nodes.append({"id": photo["id"], "job": job, "path": row["path"], "photo": photo,
                                  "geo": [lon, lat] if valid_geo else None})
        return nodes

    def run(self, run, stop):
        with self.engine.worker_lock():
            row = self.get(run)
            if row["status"] == "completed":
                raise ValueError("Analisi già completata.")
            if not A.available():
                raise RuntimeError("OpenCV con ORB, SIFT e USAC non disponibile.")
            previous = json.loads(row["configuration"])
            settings = A.Settings(**previous["settings"])
            current = A.descriptor(settings)
            start = perf_counter()
            phase, done, total = "inventory", 0, 0
            timing = {key: 0. for key in ("inventory", "read", "detectAndDescribe", "candidates", "matching", "geometry", "persist", "total")}
            timing.update({"featuresReused": 0, "matchesReused": 0, "pairCheckpoints": 0})

            def progress(stage, count, maximum, force=False):
                nonlocal phase, done, total
                phase, done, total = stage, count, maximum
                if force or not count % 16 or count == maximum:
                    self._update(run, "running", phase, done, total, timing)

            status, error = "completed", None
            threads = A.cv2.getNumThreads()
            A.cv2.setNumThreads(min(4, max(1, threads)))
            try:
                progress("inventory", 0, 0, True)
                if previous != current:
                    with self.engine.connect() as db:
                        db.execute("DELETE FROM advanced_edges WHERE run=?", (run,))
                        db.execute("UPDATE advanced_runs SET configuration=? WHERE id=?", (encode(current), run))
                nodes = self._inventory(json.loads(row["sources"]))
                timing["inventory"] = perf_counter() - start
                progress("features", 0, len(nodes), True)
                feature_refs, seen = {}, {}
                for index, node in enumerate(nodes, 1):
                    check_cancel(stop)
                    photo = node["photo"]
                    public = {"id": node["id"], "job": node["job"], "name": photo["name"], "geo": node["geo"],
                              "capture": A.value(photo, "capturedAt"), "camera": A.value(photo, "cameraModel"),
                              "optics": {key: photo["metadata"][key] for key in
                                         ("focalLengthMm", "focalLength35mmEquivalentMm", "calibratedFocalLengthPx", "calibratedOpticalCenterXPx",
                                          "calibratedOpticalCenterYPx", "gimbalYawDeg", "gimbalPitchDeg", "gimbalRollDeg", "relativeAltitudeM")
                                         if key in photo["metadata"]},
                              "quick": {key: photo["metrics"][key] for key in ("sharpness", "contrastP95P05", "darkFraction", "brightFraction", "detailFraction")
                                        if photo.get("metrics") and key in photo["metrics"]}}
                    public["state"] = "unavailable"
                    key = None
                    if photo["integrity"] == "ok" and photo.get("sha256"):
                        try:
                            path, stamp = self.engine.photo_input(node["job"], node["id"], node["path"])
                            if photo["sha256"] in seen:
                                public.update(state="duplicate", duplicateOf=seen[photo["sha256"]])
                            else:
                                key = A.feature_key(photo, settings)
                                features = self._features(key, path, stamp, photo, settings, stop, timing)
                                public.update(state="analyzed", features=features)
                                seen[photo["sha256"]] = node["id"]
                                if features["count"] >= 2:
                                    feature_refs[node["id"]] = key
                        except (OSError, ValueError, SyntaxError):
                            key = None
                    tick = perf_counter()
                    with self.engine.connect() as db:
                        db.execute("INSERT OR REPLACE INTO advanced_nodes VALUES (?, ?, ?, ?, ?)", (run, node["id"], node["job"], key, encode(public)))
                    timing["persist"] += perf_counter() - tick
                    progress("features", index, len(nodes))
                check_cancel(stop)
                tick = perf_counter()
                candidates = A.candidate_pairs([node for node in nodes if node["id"] in feature_refs], settings, json.loads(row["boxes"]))
                timing["candidates"] = perf_counter() - tick
                with self.engine.connect() as db:
                    valid = {(a, b) for a, b, _ in candidates}
                    old = {(r[0], r[1]): r[2] for r in db.execute("SELECT a,b,match FROM advanced_edges WHERE run=?", (run,))}
                    db.executemany("DELETE FROM advanced_edges WHERE run=? AND a=? AND b=?", ((run, a, b) for a, b in old.keys() - valid))
                    db.executemany("INSERT INTO advanced_edges VALUES (?, ?, ?, ?, NULL, NULL) ON CONFLICT(run,a,b) DO UPDATE SET reasons=excluded.reasons",
                                   ((run, a, b, encode(reasons)) for a, b, reasons in candidates))
                progress("matching", 0, len(candidates), True)

                @lru_cache(maxsize=24)
                def load(key):
                    with self.engine.connect() as db:
                        row = db.execute("SELECT info,blob FROM advanced_features WHERE key=?", (key,)).fetchone()
                    return json.loads(row["info"]), *A.unpack_features(row["blob"])

                pair_settings = A.digest_key([current["version"], current["backendVersion"], settings.ratio, settings.tolerance_px,
                                              settings.robust_inliers, settings.robust_ratio, settings.robust_spread])
                for index, (a, b, _) in enumerate(candidates, 1):
                    check_cancel(stop)
                    fa, fb = feature_refs[a], feature_refs[b]
                    key = A.digest_key([pair_settings, fa, fb])
                    if old.get((a, b)) == key:
                        timing["pairCheckpoints"] += 1
                    else:
                        with self.engine.connect() as db:
                            cached = db.execute("SELECT info FROM advanced_matches WHERE key=?", (key,)).fetchone()
                        if cached:
                            result = cached["info"]
                            timing["matchesReused"] += 1
                        else:
                            measured, detail = A.measure_pair(load(fa), load(fb), settings)
                            result = encode(measured)
                            timing["matching"] += measured["seconds"]["matching"]
                            timing["geometry"] += measured["seconds"]["geometry"]
                            tick = perf_counter()
                            with self.engine.connect() as db:
                                db.execute("INSERT OR IGNORE INTO advanced_matches VALUES (?, ?, ?)", (key, result, zlib.compress(encode(detail).encode())))
                            timing["persist"] += perf_counter() - tick
                        tick = perf_counter()
                        with self.engine.connect() as db:
                            db.execute("UPDATE advanced_edges SET match=?, data=? WHERE run=? AND a=? AND b=?", (key, result, run, a, b))
                        timing["persist"] += perf_counter() - tick
                    progress("matching", index, len(candidates))
                load.cache_clear()
                check_cancel(stop)
                self._prune()
            except Cancelled:
                status = "cancelled"
            except Exception as exc:
                status, error = "failed", type(exc).__name__
                raise
            finally:
                A.cv2.setNumThreads(threads)
                timing["total"] = perf_counter() - start
                self._update(run, status, "complete" if status == "completed" else phase, done, total, timing, error)

    def _features(self, key, path, stamp, photo, settings, stop, timing):
        with self.engine.connect() as db:
            cached = db.execute("SELECT info FROM advanced_features WHERE key=?", (key,)).fetchone()
        if cached:
            timing["featuresReused"] += 1
            return json.loads(cached["info"])
        info, points, desc = A.extract(path, stamp, photo, settings, stop)
        timing["read"] += info["seconds"]["read"]
        timing["detectAndDescribe"] += info["seconds"]["detectAndDescribe"]
        t = perf_counter()
        blob = A.pack_features(points, desc)
        with self.engine.connect() as db:
            db.execute("INSERT OR IGNORE INTO advanced_features VALUES (?, ?, ?)", (key, encode(info), blob))
        timing["persist"] += perf_counter() - t
        return info

    def _prune(self, limit=CACHE_BYTES):
        with self.engine.connect() as db:
            for table, cap in [("advanced_features", limit * 3 // 4), ("advanced_matches", limit // 4)]:
                db.execute(f"""DELETE FROM {table} WHERE rowid IN (
                    SELECT rowid FROM (SELECT rowid, sum(length(blob) + length(info)) OVER (ORDER BY rowid DESC) AS bytes
                                       FROM {table}) WHERE bytes > ?)
                """, (cap,))

    def clean(self):
        with self.engine.worker_lock():
            self._prune(0)
            with self.engine.connect() as db:
                db.execute("VACUUM")

    def report(self, run, anchor):
        status = self.public(self.get(run, anchor))
        if status["status"] in ("running", "queued"):
            return status
        with self.engine.connect() as db:
            nodes = [json.loads(r[0]) for r in db.execute("SELECT data FROM advanced_nodes WHERE run=? ORDER BY rowid", (run,))]
            edges = [{"a": r["a"], "b": r["b"], "reasons": json.loads(r["reasons"]),
                      **compact_pair(json.loads(r["data"]))} for r in db.execute("SELECT * FROM advanced_edges WHERE run=?", (run,))]
        usable = sum(node["state"] == "analyzed" for node in nodes)
        count = Counter(edge["class"] for edge in edges)
        return {**status, "schema": "dsc.field-check.advanced", "schemaVersion": 1, "nodes": nodes, "edges": edges,
                "counts": {"possible": usable * (usable - 1) // 2, "candidates": len(edges), "analyzed": len(edges) - count["pending"],
                           "verified": count["robust"] + count["weak"], "robust": count["robust"], "weak": count["weak"]}}

    def points(self, run, anchor, photo, limit):
        self.get(run, anchor)
        with self.engine.connect() as db:
            row = db.execute("""SELECT f.blob, f.info FROM advanced_nodes n LEFT JOIN advanced_features f ON f.key=n.feature
                              WHERE n.run=? AND n.id=?""", (run, photo)).fetchone()
        if row is None or row["blob"] is None:
            raise FileNotFoundError
        info = json.loads(row["info"])
        points, _ = A.unpack_features(row["blob"])
        return {"features": info, "points": points[:limit].tolist()}

    def pair(self, run, anchor, a, b, limit, filter_by):
        self.get(run, anchor)
        a, b = sorted((a, b))
        with self.engine.connect() as db:
            row = db.execute("""SELECT e.data, e.reasons, m.blob FROM advanced_edges e LEFT JOIN advanced_matches m ON m.key=e.match
                               WHERE e.run=? AND e.a=? AND e.b=?""", (run, a, b)).fetchone()
        if row is None or row["data"] is None:
            raise FileNotFoundError
        matches = json.loads(zlib.decompress(row["blob"])) if row["blob"] else []
        matches = [record for record in matches if filter_by == "all" or bool(record[4]) == (filter_by == "inliers")]
        return {"a": a, "b": b, "reasons": json.loads(row["reasons"]), "metrics": json.loads(row["data"]),
                "available": row["blob"] is not None, "matches": matches[:limit], "matchingFilterCount": len(matches)}


def compact_pair(value):
    if not value:
        return {"class": "pending", "inliers": 0}
    summary = {k: value.get(k) for k in ("class", "inliers", "outliers", "reciprocal", "ratio", "spread", "flags")}
    model = value["model"]
    if model:
        summary.update(model=model["model"], medianPx=model["medianPx"], metric=model["metric"])
    return summary
