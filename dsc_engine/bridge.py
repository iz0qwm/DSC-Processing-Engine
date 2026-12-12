"""Authenticated loopback interface for the desktop's own processing jobs."""

import hmac
import io
import json
import os
import re
import secrets
import shutil
import threading
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from PIL import Image, ImageOps

from . import VERSION, advanced, quality, reconstruction, reconstruction_export
from .engine import EngineBusy, FINISHED
from .quick_check import MAX_IMAGE_PIXELS

PORT = 43847
ORIGINS = {"https://mappa.droneskycheck.it"}
IDENTIFIER = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
JOB_ROUTE = re.compile(rf"/v1/jobs/({IDENTIFIER})(?:/(report|cancel|resume|context|photo|name)(?:/({IDENTIFIER}))?)?")
ADVANCED_ROUTE = re.compile(rf"/v1/jobs/({IDENTIFIER})/advanced(?:/({IDENTIFIER})(?:/(cancel|resume|points|pair))?)?")
RECONSTRUCTION_ROUTE = re.compile(rf"/v1/jobs/({IDENTIFIER})/reconstruction(?:/({IDENTIFIER})(?:/(cancel|restart|cloud|point|observations|export))?)?")
DENSE_ROUTE = re.compile(rf"/v1/jobs/({IDENTIFIER})/dense(?:/({IDENTIFIER})(?:/(cancel|cloud|depth|export))?)?")
IMAGE_SIZES = {"thumb": 280, "texture-fast": 256, "texture": 512, "texture-high": 1024, "preview": 1800,
               "preview-oriented": 1800}
ACCOUNT = re.compile(r"[A-Za-z0-9._:@-]{1,128}")
MAX_BODY = 256 * 1024
MAX_CONTEXT_BODY = 2 * 1024 * 1024
IDLE_SECONDS = 8 * 3600


class Rejected(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def validate_context(key, value):
    if value is None:
        return
    if not isinstance(value, dict):
        raise Rejected(400, "Configurazione non valida.")
    if key == "mission":
        required = {"missionId", "flightPlanId", "revisionId"}
        valid = value.keys() == required and isinstance(value["missionId"], str) and ACCOUNT.fullmatch(value["missionId"])
        if valid:
            pair = [value["flightPlanId"], value["revisionId"]]
            valid = pair == [None, None] or all(isinstance(item, str) and ACCOUNT.fullmatch(item) for item in pair)
    else:
        allowed = {"settings", "excluded", "points", "planned", "includes", "view"}
        valid = value.keys() <= allowed and isinstance(value.get("settings"), dict)
        excluded = value.get("excluded", [])
        valid = valid and isinstance(excluded, list) and len(excluded) <= 30000 and all(
            isinstance(photo, str) and re.fullmatch(IDENTIFIER, photo) for photo in excluded)
        valid = valid and isinstance(value.get("view", {}), dict)
    if not valid:
        raise Rejected(400, "Configurazione non valida.")


class Bridge:
    def __init__(self, engine, choose_folder, *, port=PORT, origins=None):
        self.engine = engine
        self.choose_folder = choose_folder
        self.origins = frozenset(ORIGINS if origins is None else origins)
        self.lock = threading.Lock()
        self.pairing = None
        self.sessions = {}
        self.active = None
        self.processing_thread = None
        self.image_slots = threading.BoundedSemaphore(4)
        self.thumbnail_cache = engine.database.parent / "thumbnails-v2"
        self.thumbnail_cache.mkdir(exist_ok=True)
        self.server = ThreadingHTTPServer(("127.0.0.1", port), Request)
        self.server.bridge = self
        self.host = f"127.0.0.1:{self.server.server_port}"
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()

    def close(self):
        with self.lock:
            if self.active is not None:
                self.active[1].set()
            processing = self.processing_thread
        self.disconnect()
        self.server.shutdown()
        self.server.server_close()
        if processing is not None:
            processing.join(timeout=5)

    def disconnect(self):
        with self.lock:
            self.pairing = None
            self.sessions.clear()

    def pair_code(self):
        with self.lock:
            code = secrets.token_urlsafe(18)
            self.pairing = (code, monotonic() + 300)
            return code

    def connect(self, origin, data):
        uid, code = data.get("account"), data.get("code")
        if not isinstance(uid, str) or not ACCOUNT.fullmatch(uid) or not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{24}", code):
            raise Rejected(400, "Codice o account locale non valido.")
        with self.lock:
            self._expire()
            if not self.pairing or monotonic() >= self.pairing[1] or not hmac.compare_digest(self.pairing[0], code):
                raise Rejected(403, "Codice di collegamento scaduto o non valido.")
            if len(self.sessions) >= 24:
                raise Rejected(429, "Troppe sessioni locali. Scollegale dal motore.")
            self.pairing = None
            token = secrets.token_urlsafe(32)
            self.sessions[token] = (origin, uid, monotonic() + IDLE_SECONDS)
            return token

    def _expire(self):
        clock = monotonic()
        self.sessions = {key: state for key, state in self.sessions.items() if state[2] > clock}

    def authenticate(self, origin, token):
        with self.lock:
            self._expire()
            state = self.sessions.get(token)
            if state is None or state[0] != origin:
                raise Rejected(401, "Collega di nuovo il Processing Engine.")
            self.sessions[token] = (*state[:2], monotonic() + IDLE_SECONDS)
            return state[1]

    def linked_accounts(self):
        with self.lock:
            self._expire()
            return sorted({session[1] for session in self.sessions.values()})

    def adopt_local(self, job_id, owner):
        with self.lock:
            self._expire()
            if not any(session[1] == owner for session in self.sessions.values()):
                return False
            return self.engine.adopt_standalone(job_id, owner)

    def _start(self, job_id, operation):
        stop = threading.Event()

        def run():
            try:
                operation(stop)
            finally:
                with self.lock:
                    self.active = None
                    self.processing_thread = None

        with self.lock:
            if self.active is not None:
                raise Rejected(409, "Il motore sta già elaborando un'acquisizione.")
            self.active = (job_id, stop)
            self.processing_thread = threading.Thread(target=run, daemon=True)
            self.processing_thread.start()

    def start_job(self, job_id):
        def operation(stop):
            try:
                self.engine.run(job_id, stop)
            except (EngineBusy, OSError, RuntimeError, ValueError):
                if self.engine.get(job_id)["status"] == "queued":
                    self.engine._finish(job_id, "failed", "EngineBusy")
        self._start(job_id, operation)

    def start_advanced(self, run_id):
        def operation(stop):
            try:
                self.engine.advanced.run(run_id, stop)
            except Exception as error:
                if self.engine.advanced.get(run_id)["status"] in ("queued", "interrupted", "cancelled"):
                    self.engine.advanced._update(run_id, "failed", "inventory", 0, 0, {}, type(error).__name__)
        self._start(run_id, operation)

    def start_reconstruction(self, run_id):
        def operation(stop):
            try:
                self.engine.reconstruction.run(run_id, stop)
            except Exception:
                current = self.engine.reconstruction.get(run_id)
                if current["status"] in ("queued", "interrupted"):
                    self.engine.reconstruction.update(run_id, "interrupted", "inventory", {}, "EngineBusy")
        self._start(run_id, operation)

    def start_dense(self, run_id):
        def operation(stop):
            try:
                self.engine.dense.run(run_id, stop)
            except Exception:
                if self.engine.dense.get(run_id)["status"] == "queued":
                    self.engine.dense.update(run_id, "failed", {}, "EngineBusy")
        self._start(run_id, operation)

    def image(self, job_id, photo_id, query):
        variant = query.get("kind", ["thumb"])[0]
        if variant not in IMAGE_SIZES and variant not in ("tile", "metrics"):
            raise Rejected(400, "Dimensione immagine non valida.")
        path, stamp = self.engine.photo_input(job_id, photo_id)
        if not self.image_slots.acquire(blocking=False):
            raise Rejected(429, "Il motore sta preparando altre immagini.")
        try:
            cached = self.thumbnail_cache / f"{job_id}-{photo_id}-{variant}.jpg"
            cacheable = variant in ("thumb", "texture-fast", "texture", "texture-high")
            if cacheable and cached.is_file():
                return cached.read_bytes()
            with path.open("rb") as source, Image.open(source, formats=["JPEG"]) as image:
                stat = os.fstat(source.fileno())
                # Windows fstat can report a different creation timestamp than stat(path).
                # The path itself has already been checked against the complete checkpoint.
                expected_size, expected_mtime, _, expected_inode = map(int, stamp.split(":"))
                if (stat.st_size, stat.st_mtime_ns, stat.st_ino) != (expected_size, expected_mtime, expected_inode):
                    raise FileNotFoundError
                if image.width * image.height > MAX_IMAGE_PIXELS:
                    raise Rejected(422, "La fotografia supera il limite di analisi.")
                if variant in ("tile", "metrics"):
                    x, y = [int(query.get(key, ["0"])[0]) for key in ("x", "y")]
                    if not (0 <= x < image.width and 0 <= y < image.height):
                        raise Rejected(400, "Porzione fuori dall’immagine.")
                    prepared = image.crop((x, y, min(image.width, x + 768), min(image.height, y + 768))).convert("RGB")
                else:
                    size = IMAGE_SIZES[variant]
                    source_image = ImageOps.exif_transpose(image) if variant == "preview-oriented" else image
                    source_image.thumbnail((size, size), Image.Resampling.LANCZOS)
                    prepared = source_image.convert("RGB")
                if variant == "metrics":
                    result = quality.measure(prepared, quality.Settings(max_side_px=768))
                    return {key: value for key, value in result.items() if key not in ("dhash", "tone", "structure")}
                out = io.BytesIO()
                prepared.save(out, "JPEG", quality=88 if variant == "tile" else 83)
                data = out.getvalue()
            if cacheable:
                temporary = cached.with_name(f"{cached.stem}-{secrets.token_hex(4)}.tmp")
                try:
                    temporary.write_bytes(data)
                    temporary.replace(cached)
                except OSError:
                    temporary.unlink(missing_ok=True)
            return data
        finally:
            self.image_slots.release()


class Request(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(8)

    def log_message(self, *_):
        pass

    def send_data(self, status, body=b"", content_type="application/json; charset=utf-8"):
        self.send_response(status)
        origin = self.headers.get("Origin")
        if origin in self.server.bridge.origins and self.headers.get("Host") == self.server.bridge.host:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Vary", "Origin")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def send_json(self, status, data):
        self.send_data(status, json.dumps(data, ensure_ascii=False, allow_nan=False).encode())

    def send_artifact(self, path, content_type):
        with path.open("rb") as source:
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
            self.send_header("Vary", "Origin")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
            self.end_headers()
            shutil.copyfileobj(source, self.wfile, length=128 * 1024)

    def body(self, maximum=MAX_BODY):
        if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
            raise Rejected(415, "È richiesto un oggetto JSON.")
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= maximum:
            raise Rejected(413, "Richiesta troppo grande o vuota.")
        data = json.loads(self.rfile.read(length))
        if not isinstance(data, dict):
            raise Rejected(400, "È richiesto un oggetto JSON.")
        return data

    def handle_api(self):
        bridge = self.server.bridge
        origin = self.headers.get("Origin")
        if origin not in bridge.origins or self.headers.get("Host") != bridge.host:
            raise Rejected(403, "Origine del browser non autorizzata.")
        url = urlsplit(self.path)
        route = url.path
        if self.command == "OPTIONS":
            return self.send_data(204)
        if route == "/v1/status" and self.command == "GET":
            features = ["scene-view", "acquisition-name", "texture-quality", "reconstruction-preview", "reconstruction-references"]
            if advanced.available():
                features.append("advanced-check")
            if reconstruction.available():
                features.append("reconstruction-check")
            features.append("dense-reconstruction")
            return self.send_json(200, {"version": VERSION, "protocol": 1, "features": features})
        if route == "/v1/pair" and self.command == "POST":
            return self.send_json(200, {"token": bridge.connect(origin, self.body())})
        authorization = self.headers.get("Authorization", "")
        if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", authorization):
            raise Rejected(401, "Collega il Processing Engine per usare questa operazione.")
        token = authorization[7:]
        owner = bridge.authenticate(origin, token)
        if route == "/v1/logout" and self.command == "POST":
            with bridge.lock:
                bridge.sessions.pop(token, None)
            return self.send_data(204)
        if route == "/v1/jobs":
            if self.command == "GET":
                return self.send_json(200, {"jobs": bridge.engine.owned_jobs(owner)})
            if self.body():
                raise Rejected(400, "La cartella va selezionata sul desktop.")
            folder = bridge.choose_folder(owner)
            bridge.authenticate(origin, token)
            if not folder:
                raise Rejected(409, "Selezione della cartella annullata.")
            job_id = bridge.engine.create(folder, owner=owner)
            bridge.start_job(job_id)
            return self.send_json(202, {"id": job_id})
        advanced_match = ADVANCED_ROUTE.fullmatch(route)
        if advanced_match:
            return self.handle_advanced(bridge, owner, advanced_match.groups(), parse_qs(url.query, max_num_fields=5))
        reconstruction_match = RECONSTRUCTION_ROUTE.fullmatch(route)
        if reconstruction_match:
            return self.handle_reconstruction(bridge, owner, reconstruction_match.groups(),
                                              parse_qs(url.query, max_num_fields=3))
        dense_match = DENSE_ROUTE.fullmatch(route)
        if dense_match:
            return self.handle_dense(bridge, owner, dense_match.groups(), parse_qs(url.query, max_num_fields=2))
        match = JOB_ROUTE.fullmatch(route)
        if not match or not bridge.engine.owns(match[1], owner):
            raise Rejected(404, "Acquisizione non disponibile.")
        job_id, action, photo_id = match.groups()
        if (action == "photo") != bool(photo_id):
            raise Rejected(404, "Operazione non disponibile.")
        job = bridge.engine.get(job_id)
        if action == "report" and self.command == "GET":
            if job["status"] not in FINISHED:
                raise Rejected(409, "Il rapporto è disponibile a elaborazione ferma.")
            return self.send_json(200, {"report": bridge.engine.report(job_id), "context": bridge.engine.context(job_id),
                                        "title": bridge.engine.title(job_id)})
        if action == "name" and self.command == "POST":
            return self.send_json(200, {"title": bridge.engine.rename(job_id, self.body().get("title"))})
        if action == "photo" and photo_id and self.command == "GET":
            data = bridge.image(job_id, photo_id, parse_qs(url.query, max_num_fields=4))
            if isinstance(data, dict):
                return self.send_json(200, data)
            return self.send_data(200, data, "image/jpeg")
        if action == "context" and self.command == "POST":
            body = self.body(MAX_CONTEXT_BODY)
            key = body.get("key")
            if key not in ("scene", "mission"):
                raise Rejected(400, "Tipo di contesto non valido.")
            value = body.get("value")
            validate_context(key, value)
            bridge.engine.update_context(job_id, key, value)
            return self.send_data(204)
        if action == "resume" and self.command == "POST" and job["status"] != "completed":
            bridge.start_job(job_id)
            return self.send_data(204)
        if action == "cancel" and self.command == "POST":
            with bridge.lock:
                if not bridge.active or bridge.active[0] != job_id:
                    raise Rejected(409, "L’acquisizione non è in esecuzione.")
                bridge.active[1].set()
            return self.send_data(204)
        raise Rejected(404, "Operazione non disponibile.")

    def handle_dense(self, bridge, owner, route, query):
        anchor, run, action = route
        store = bridge.engine.dense
        if not bridge.engine.owns(anchor, owner):
            raise Rejected(404, "Acquisizione non disponibile.")
        if run is None:
            if self.command == "GET":
                return self.send_json(200, {"runs": store.list(anchor), "capability": store.capability()})
            if self.command == "POST":
                with bridge.lock:
                    if bridge.active:
                        raise Rejected(409, "Il motore sta già elaborando un'acquisizione.")
                try:
                    run = store.start(anchor, owner, self.body())
                except (ValueError, RuntimeError) as error:
                    raise Rejected(400, str(error)) from error
                try:
                    bridge.start_dense(run)
                except Rejected:
                    store.update(run, "failed", {}, "EngineBusy")
                    raise
                return self.send_json(202, {"id": run})
        item = store.get(run, anchor)
        if self.command == "GET":
            if action is None:
                return self.send_json(200, store.report(item))
            if action == "cloud":
                return self.send_artifact(store.artifact(item, "cloud.bin"), "application/octet-stream")
            if action == "depth":
                image = query.get("image", [""])[0]
                if image.isascii() and image.isdigit() and len(image) <= 10:
                    return self.send_artifact(store.artifact(item, f"depth/{image}.png"), "image/png")
            if action == "export":
                file = {"zip": ("dense.zip", "application/zip"), "ply": ("dense.ply", "application/octet-stream"),
                        "json": ("report.json", "application/json")}.get(query.get("kind", ["zip"])[0])
                if file:
                    return self.send_artifact(store.artifact(item, file[0]), file[1])
        if self.command == "POST" and action == "cancel":
            with bridge.lock:
                if not bridge.active or bridge.active[0] != run:
                    raise Rejected(409, "La densificazione non è in esecuzione.")
                bridge.active[1].set()
            return self.send_data(204)
        raise Rejected(404, "Operazione non disponibile.")

    def handle_advanced(self, bridge, owner, route, query):
        anchor, run, action = route
        store = bridge.engine.advanced
        if not bridge.engine.owns(anchor, owner):
            raise Rejected(404, "Acquisizione non disponibile.")
        if run is None:
            if self.command == "GET":
                runs = [row for row in store.list(anchor) if all(bridge.engine.owns(job, owner) for job in row["sources"])]
                return self.send_json(200, {"runs": runs})
            if self.command == "POST":
                if not advanced.available():
                    raise Rejected(503, "Installa OpenCV con ORB, SIFT e USAC per Advanced Check.")
                data = self.body(MAX_CONTEXT_BODY)
                run = store.start(anchor, owner, data)
                try:
                    bridge.start_advanced(run)
                except Rejected:
                    store._update(run, "interrupted", "inventory", 0, 0, {}, "EngineBusy")
                    raise
                return self.send_json(202, {"id": run})
        else:
            row = store.get(run, anchor)
            if not all(bridge.engine.owns(job, owner) for job in json.loads(row["sources"])):
                raise Rejected(404, "Analisi non disponibile.")
            if self.command == "GET":
                if action is None:
                    return self.send_json(200, store.report(run, anchor))
                if action in ("pair", "points"):
                    limit = min(1500, max(1, int(query.get("limit", ["300"])[0])))
                    if action == "points":
                        return self.send_json(200, store.points(run, anchor, query.get("photo", [""])[0], limit))
                    filter_by = query.get("filter", ["all"])[0]
                    if filter_by not in ("all", "inliers", "outliers"):
                        raise ValueError("Filtro non valido.")
                    return self.send_json(200, store.pair(run, anchor, query.get("a", [""])[0], query.get("b", [""])[0], limit, filter_by))
            elif action == "resume" and row["status"] in ("queued", "cancelled", "interrupted", "failed"):
                bridge.start_advanced(run)
                return self.send_data(204)
            elif action == "cancel":
                with bridge.lock:
                    if not bridge.active or bridge.active[0] != run:
                        raise Rejected(409, "L'analisi non è in esecuzione.")
                    bridge.active[1].set()
                return self.send_data(204)
        raise Rejected(404, "Operazione Advanced Check non disponibile.")

    def handle_reconstruction(self, bridge, owner, route, query):
        anchor, run, action = route
        store = bridge.engine.reconstruction
        if not bridge.engine.owns(anchor, owner):
            raise Rejected(404, "Acquisizione non disponibile.")
        if run is None:
            if self.command == "GET":
                runs = [row for row in store.list(anchor)
                        if all(bridge.engine.owns(job, owner) for job in row["sources"])]
                return self.send_json(200, {"runs": runs})
            if self.command == "POST":
                body = self.body(MAX_CONTEXT_BODY)
                if body.get("preview") is True:
                    return self.send_json(200, store.preview(anchor, owner, body))
                if not reconstruction.available():
                    raise Rejected(503, f"Installa PyCOLMAP {reconstruction.BACKEND_VERSION} per Reconstruction Check.")
                run = store.start(anchor, owner, body)
                try:
                    bridge.start_reconstruction(run)
                except Rejected:
                    store.update(run, "interrupted", "inventory", {}, "EngineBusy")
                    raise
                return self.send_json(202, {"id": run})
        else:
            item = store.get(run, anchor)
            if not all(bridge.engine.owns(job, owner) for job in item["sources"]):
                raise Rejected(404, "Ricostruzione non disponibile.")
            if self.command == "GET":
                if action is None:
                    return self.send_json(200, store.report(item))
                if action in ("cloud", "point", "observations"):
                    model = int(query.get("model", ["0"])[0])
                    if not 0 <= model <= reconstruction.MAX_PHOTOS:
                        raise ValueError("Modello non valido.")
                    if action == "cloud":
                        return self.send_artifact(store.artifact(item, f"cloud-{model}.bin"), "application/octet-stream")
                    if action == "observations":
                        photo = query.get("photo", [""])[0]
                        if not re.fullmatch(IDENTIFIER, photo):
                            raise ValueError("Fotografia non valida.")
                        if not bridge.image_slots.acquire(blocking=False):
                            raise Rejected(429, "Il motore sta preparando altre immagini.")
                        try:
                            return self.send_json(200, store.observations(item, model, photo))
                        finally:
                            bridge.image_slots.release()
                    point = int(query.get("id", ["-1"])[0])
                    if not 0 <= point <= 2**32 - 1:
                        raise ValueError("Punto non valido.")
                    return self.send_json(200, store.point(item, model, point))
                if action == "export":
                    return self.export_reconstruction(store, item, query)
            elif action == "restart" and item["status"] in ("queued", "interrupted", "failed", "cancelled"):
                if not reconstruction.available():
                    raise Rejected(503, "Installa PyCOLMAP per riavviare la ricostruzione.")
                bridge.start_reconstruction(run)
                return self.send_data(204)
            elif action == "cancel":
                with bridge.lock:
                    if not bridge.active or bridge.active[0] != run:
                        raise Rejected(409, "La ricostruzione non è in esecuzione.")
                    bridge.active[1].set()
                return self.send_data(204)
        raise Rejected(404, "Operazione Reconstruction Check non disponibile.")

    def export_reconstruction(self, store, item, query):
        from pathlib import Path

        kind = query.get("kind", ["zip"])[0]
        if kind == "zip":
            return self.send_artifact(store.artifact(item, "reconstruction.zip"), "application/zip")
        if item["status"] != "completed":
            raise Rejected(409, "La ricostruzione è ancora in elaborazione.")
        report = store.report(item)
        if kind == "json":
            return self.send_json(200, report)
        if kind == "csv" and "model" not in query:
            return self.send_data(200, reconstruction_export.camera_csv(report["models"]), "text/csv; charset=utf-8")
        model_id = int(query.get("model", ["0"])[0])
        model = next((model for model in report["models"] if model["id"] == model_id), None)
        if model is None:
            raise Rejected(404, "Modello non disponibile.")
        reference = query.get("reference", ["local"])[0] if kind != "native" else "local"
        if reference not in model["references"]["available"]:
            raise Rejected(400, "Riferimento di esportazione non disponibile.")
        frame = model["references"]["available"][reference]
        if kind == "csv":
            return self.send_data(200, reconstruction_export.camera_csv([model], frame), "text/csv; charset=utf-8")
        if kind == "ply" and reference == "local":
            path = store.artifact(item, "points.sqlite3").parent / "models" / str(model_id) / "points-local.ply"
            return self.send_artifact(path, "application/octet-stream")
        if kind == "geojson":
            return self.send_json(200, reconstruction_export.geojson(model, frame, reference))
        if kind in ("native", "model", "ply"):
            database = store.artifact(item, "points.sqlite3")
            with tempfile.TemporaryDirectory(dir=store.root, prefix="export-") as work:
                if kind == "ply":
                    artifact = Path(work) / "points.ply"
                    reconstruction_export.ply(database, artifact, model, frame)
                    return self.send_artifact(artifact, "application/octet-stream")
                artifact = reconstruction_export.selected_archive(Path(work), database, report, model, reference, native=kind == "native")
                return self.send_artifact(artifact, "application/zip")
        raise Rejected(404, "Esportazione non disponibile.")

    def dispatch(self):
        try:
            self.handle_api()
        except Rejected as error:
            self.send_json(error.status, {"error": str(error)})
        except FileNotFoundError:
            self.send_json(404, {"error": "Fotografia locale spostata, modificata o non disponibile."})
        except (ValueError, TypeError, RecursionError):
            self.send_json(400, {"error": "Dati della richiesta non validi."})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            self.send_json(500, {"error": "Il motore locale non ha completato la richiesta."})

    do_OPTIONS = do_GET = do_POST = dispatch
