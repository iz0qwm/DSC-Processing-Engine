import io
import json
import tempfile
import threading
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from dsc_engine.bridge import Bridge, Request, ORIGINS
from dsc_engine import advanced, reconstruction
from dsc_engine.engine import Engine


class BridgeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.images = self.root / "private-local-fixture"
        self.images.mkdir()
        self.picture = self.images / "capture.jpg"
        Image.new("RGB", (1200, 1000), "royalblue").save(self.picture)
        self.engine = Engine(self.root / "engine")
        self.bridge = Bridge(self.engine, lambda _owner: self.images, port=0)
        self.addCleanup(self.bridge.close)
        self.origin = next(iter(ORIGINS))

    def request(self, method, path, body=None, token=None, origin=None, host=None):
        request = object.__new__(Request)
        request.command, request.path, request.server = method, path, self.bridge.server
        request.headers = Message()
        request.headers["Host"] = host or self.bridge.host
        request.headers["Origin"] = self.origin if origin is None else origin
        if token:
            request.headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(body).encode() if body is not None else b""
        if data:
            request.headers["Content-Type"] = "application/json"
            request.headers["Content-Length"] = str(len(data))
        request.rfile = io.BytesIO(data)
        request.wfile = io.BytesIO()
        request.send_response = lambda status: setattr(request, "status", status)
        headers = {}
        request.send_header = lambda key, value: headers.update({key: value})
        request.end_headers = lambda: None
        request.dispatch()
        payload = request.wfile.getvalue()
        if payload and headers.get("Content-Type", "").startswith("application/json"):
            payload = json.loads(payload)
        return request.status, payload, headers

    def pair(self, user="pilot-A"):
        status, response, _ = self.request("POST", "/v1/pair", {"account": user, "code": self.bridge.pair_code()})
        self.assertEqual(status, 200)
        return response["token"]

    def process(self, user="pilot-A"):
        job = self.engine.create(self.images, owner=user)
        self.engine.run(job, threading.Event())
        return job, self.engine.report(job)["photos"][0]["id"]

    @unittest.skipUnless(advanced.available(), "OpenCV")
    def test_advanced_routes_and_cross_account_sources(self):
        job, image = self.process()
        foreign, _ = self.process("pilot-B")
        allowed, another = self.pair(), self.pair("pilot-B")
        route = f"/v1/jobs/{job}/advanced"
        self.assertEqual(self.request("POST", route, {"sources": [foreign]}, token=allowed)[0], 400)
        with patch.object(self.bridge, "start_advanced", side_effect=lambda run: self.engine.advanced.run(run, threading.Event())):
            status, response, _ = self.request("POST", route, {"preset": "rapid"}, token=allowed)
        self.assertEqual(status, 202)
        run = response["id"]
        response = self.request("GET", f"{route}/{run}", token=allowed)[1]
        self.assertEqual(response["status"], "completed")
        self.assertEqual(response["nodes"][0]["id"], image)
        self.assertEqual(self.request("GET", f"{route}/{run}", token=another)[0], 404)
        self.assertEqual(self.request("GET", f"/v1/jobs/{foreign}/advanced/{run}", token=another)[0], 404)
        response = self.request("GET", f"{route}/{run}/points?photo={image}", token=allowed)[1]
        self.assertNotIn("descriptors", response)
        self.assertEqual(self.request("GET", f"{route}/{run}/points?photo={image}", token=another)[0], 404)

    def test_loopback_and_cors(self):
        self.assertEqual(self.bridge.server.server_address[0], "127.0.0.1")
        status, _, headers = self.request("OPTIONS", "/v1/jobs")
        self.assertEqual(status, 204)
        self.assertEqual(headers["Access-Control-Allow-Origin"], self.origin)
        for spoof in ({"origin": "https://invalid.example"}, {"host": "private.invalid:43847"}, {"origin": "null"}):
            status, _, headers = self.request("GET", "/v1/status", **spoof)
            self.assertEqual(status, 403)
            self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_dense_discovery_requires_owner_and_missing_backend_blocks_start(self):
        job, _ = self.process()
        owner, other = self.pair(), self.pair("pilot-B")
        route = f"/v1/jobs/{job}/dense"
        with patch.object(self.engine.dense, "capability", return_value={"available": False, "reason": "Dipendenze mancanti"}):
            self.assertEqual(self.request("GET", route, token=other)[0], 404)
            self.assertFalse(self.request("GET", route, token=owner)[1]["capability"]["available"])
            self.assertEqual(self.request("POST", route, {"sparse": "example"}, token=owner)[0], 400)
            self.assertEqual(self.engine.dense.list(job), [])

    def test_reconstruction_optional_and_scoped_to_own_sources(self):
        job, image = self.process()
        foreign, _ = self.process("pilot-B")
        owner, other = self.pair(), self.pair("pilot-B")
        route = f"/v1/jobs/{job}/reconstruction"
        with patch.object(reconstruction, "available", return_value=False):
            self.assertNotIn("reconstruction-check", self.request("GET", "/v1/status")[1]["features"])
            self.assertEqual(self.request("POST", route, {}, token=owner)[0], 503)
            self.assertEqual(self.request("GET", f"/v1/jobs/{job}/report", token=owner)[0], 200)
        with patch.object(reconstruction, "available", return_value=True), patch.object(self.bridge, "start_reconstruction"):
            self.assertEqual(self.request("POST", route, {"sources": [foreign]}, token=owner)[0], 400)
            status, data, _ = self.request("POST", route, {"excluded": [image]}, token=owner)
        self.assertEqual(status, 202)
        run = data["id"]
        row = self.request("GET", f"{route}/{run}", token=owner)[1]
        self.assertEqual(row["anchor"], job)
        self.assertEqual(row["config"]["excluded"], [image])
        self.assertEqual(self.request("GET", f"{route}/{run}", token=other)[0], 404)
        self.assertEqual(self.request("GET", f"/v1/jobs/{foreign}/reconstruction/{run}", token=other)[0], 404)
        self.assertEqual(self.request("GET", f"{route}/{run}/cloud?model=0", token=owner)[0], 404)

    def test_pairing_one_shot_expiry_and_logout(self):
        code = self.bridge.pair_code()
        status, data, _ = self.request("POST", "/v1/pair", {"account": "pilot-A", "code": code})
        self.assertEqual(status, 200)
        self.assertEqual(self.request("POST", "/v1/pair", {"account": "pilot-B", "code": code})[0], 403)
        token = data["token"]
        self.assertEqual(self.request("GET", "/v1/jobs", token=token)[0], 200)
        self.assertEqual(self.request("POST", "/v1/logout", token=token)[0], 204)
        self.assertEqual(self.request("GET", "/v1/jobs", token=token)[0], 401)
        code = self.bridge.pair_code()
        with patch("dsc_engine.bridge.monotonic", return_value=self.bridge.pairing[1] + 1):
            self.assertEqual(self.request("POST", "/v1/pair", {"account": "pilot-A", "code": code})[0], 403)

    def test_job_ownership_and_no_paths(self):
        job, image = self.process()
        owned = self.pair()
        other = self.pair("pilot-B")
        foreign = self.request("GET", "/v1/jobs", token=other)[1]
        self.assertEqual(foreign, {"jobs": []})
        self.assertEqual(self.request("GET", f"/v1/jobs/{job}/report", token=other)[0], 404)
        self.assertEqual(self.request("GET", f"/v1/jobs/{job}/photo/{image}", token=other)[0], 404)
        report = self.request("GET", f"/v1/jobs/{job}/report", token=owned)[1]
        acquisition = report["report"]["acquisition"]
        self.assertEqual(acquisition["title"], self.images.name)
        self.assertEqual(acquisition["dateType"], "imported")
        serialized = json.dumps(report)
        self.assertNotIn(json.dumps(str(self.images))[1:-1], serialized)
        self.assertNotIn(self.images.as_posix(), serialized)
        self.assertEqual(self.request("POST", "/v1/jobs", {"folder": "C:/"}, token=owned)[0], 400)
        self.assertEqual(self.request("GET", f"/v1/jobs/{job}/photo/..%2fother", token=owned)[0], 404)
        self.bridge.disconnect()
        self.assertEqual(self.request("GET", "/v1/jobs", token=owned)[0], 401)
        self.assertEqual(self.request("GET", "/v1/jobs", token=other)[0], 401)

    def test_thumbnail_metrics_and_changed_original(self):
        job, image = self.process()
        token = self.pair()
        endpoint = f"/v1/jobs/{job}/photo/{image}"
        status, jpeg, _ = self.request("GET", f"{endpoint}?kind=texture", token=token)
        self.assertEqual(status, 200)
        with Image.open(io.BytesIO(jpeg)) as decoded:
            self.assertEqual(max(decoded.size), 512)
        for variant, expected in (("texture-fast", 256), ("texture-high", 1024)):
            status, jpeg, _ = self.request("GET", f"{endpoint}?kind={variant}", token=token)
            self.assertEqual(status, 200)
            with Image.open(io.BytesIO(jpeg)) as decoded:
                self.assertEqual(max(decoded.size), expected)
        status, metrics, _ = self.request("GET", f"{endpoint}?kind=metrics&x=100&y=200", token=token)
        self.assertEqual(status, 200)
        self.assertEqual(metrics["analysisWidthPx"], 768)
        self.assertEqual(self.request("GET", f"{endpoint}?kind=tile&x=15000&y=0", token=token)[0], 400)
        self.picture.write_bytes(b"Replacement")
        self.assertEqual(self.request("GET", endpoint, token=token)[0], 404)

    def test_reopening_keeps_context_and_timing(self):
        job, _ = self.process()
        token = self.pair()
        target = f"/v1/jobs/{job}"
        association = {"missionId": "m1", "flightPlanId": "fp", "revisionId": "5"}
        self.assertEqual(self.request("POST", f"{target}/context", {"key": "mission", "value": association}, token=token)[0], 204)
        self.assertEqual(self.request("POST", f"{target}/context", {"key": "folder", "value": "C:/"}, token=token)[0], 400)
        report = self.request("GET", f"{target}/report", token=token)[1]
        self.assertEqual(report["context"]["mission"], association)
        timing = report["report"]["performance"]
        self.assertGreater(timing["activeSeconds"], 0)
        self.assertIsNotNone(timing["completedAt"])
        fresh = Engine(self.root / "engine")
        self.assertTrue(fresh.owns(job, "pilot-A"))
        self.assertEqual(fresh.context(job)["mission"], association)

    def test_explicit_adoption_and_rename_keep_report_images_and_owner(self):
        job, image = self.process(None)
        original = self.engine.report(job)
        owner = self.pair()
        other = self.pair("pilot-B")
        route = f"/v1/jobs/{job}"
        self.assertEqual(self.request("GET", f"{route}/report", token=owner)[0], 404)
        self.assertEqual(self.request("POST", f"{route}/adopt", {"owner": "pilot-A"}, token=owner)[0], 404)
        self.assertFalse(self.bridge.adopt_local(job, "offline"))
        self.assertTrue(self.bridge.adopt_local(job, "pilot-A"))
        self.assertFalse(self.bridge.adopt_local(job, "pilot-B"))
        self.assertEqual(self.request("POST", f"{route}/name", {"title": "Foreign"}, token=other)[0], 404)
        self.assertEqual(self.request("GET", f"{route}/photo/{image}", token=other)[0], 404)
        self.assertEqual(self.request("POST", f"{route}/name", {"title": "  Sheffield Cross — prova  "}, token=owner)[1]["title"],
                         "Sheffield Cross — prova")
        self.assertEqual(self.request("POST", f"{route}/name", {"title": " "}, token=owner)[0], 400)
        view = {"settings": {"height": 62.5}, "view": {"layers": ["coverage"], "left": False}, "excluded": [image]}
        self.assertEqual(self.request("POST", f"{route}/context", {"key": "scene", "value": view}, token=owner)[0], 204)
        result = self.request("GET", f"{route}/report", token=owner)[1]
        self.assertEqual(result["context"]["scene"], view)
        fresh_title = self.engine.title(job)
        self.assertNotEqual(fresh_title, original["acquisition"]["title"])
        expected = original | {"acquisition": original["acquisition"] | {"title": fresh_title}}
        self.assertEqual(result["report"], expected)
        self.assertEqual(self.request("GET", f"{route}/photo/{image}?kind=texture", token=owner)[0], 200)
        fresh = Engine(self.root / "engine")
        self.assertEqual(fresh.owned_jobs("pilot-A")[0]["title"], "Sheffield Cross — prova")
        self.assertEqual(fresh.context(job)["scene"], view)
        self.assertEqual(fresh.owned_jobs("pilot-B"), [])
