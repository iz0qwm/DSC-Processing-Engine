"""Packaged desktop smoke test with disposable images and catalog."""
from pathlib import Path
import sys
import tkinter as tk
from dsc_engine import VERSION

TITLE = "DSC Processing Engine"


def check_bundle():
    """Exercise the packaged libraries on synthetic inputs in a disposable catalog."""
    import pycolmap
    from dsc_engine.dense import background_priority
    import json
    import tempfile
    import threading
    from http.client import HTTPConnection

    import numpy as np
    from PIL import Image
    from dsc_engine import advanced
    from dsc_engine.bridge import Bridge, ORIGINS
    from dsc_engine.engine import Engine
    from dsc_engine.quick_check import write_report

    def require(ok):
        if not ok:
            raise RuntimeError("Verifica del pacchetto non riuscita")

    stage = 10
    try:
        root = tk.Tk()
        root.withdraw()
        tk.Label(root, text=TITLE).pack()
        root.update_idletasks()
        root.destroy()
        stage = 11
        require(advanced.available() and pycolmap.__version__ == "4.2.1")
        with tempfile.TemporaryDirectory(prefix="DSC-test-") as work:
            folder = Path(work) / "esempio locale"
            folder.mkdir()
            texture = np.random.default_rng(108).integers(10, 245, (480, 640), dtype=np.uint8)
            for i in range(2):
                Image.fromarray(np.roll(texture, i * 6, axis=1)).convert("RGB").save(folder / f"{i}.jpg", quality=96)
            engine = Engine(Path(work) / "catalog")
            stop = threading.Event()
            stage = 12
            job = engine.create(folder, owner="demo")
            engine.run(job, stop)
            report = engine.report(job)
            require(report["summary"]["photos"] == 2 and all(x["integrity"] == "ok" for x in report["photos"]))
            for ext in (".json", ".csv"):
                write_report(report, Path(work) / ("report" + ext))
            for stage, preset in [(13, "rapid"), (14, "deep")]:
                run = engine.advanced.start(job, "demo", {"preset": preset})
                engine.advanced.run(run, stop)
                result = engine.advanced.report(run, job)
                require(result["status"] == "completed" and result["counts"]["analyzed"] == 1
                        and result["edges"][0]["inliers"] > 10)
            stage = 15
            bridge = Bridge(engine, lambda _: None, port=0)
            try:
                def request(method, path, status, data=None, token=None):
                    headers = {"Origin": next(iter(ORIGINS)), "Content-Type": "application/json"}
                    if token:
                        headers["Authorization"] = "Bearer " + token
                    conn = HTTPConnection("127.0.0.1", bridge.server.server_port, timeout=5)
                    try:
                        conn.request(method, "/v1/" + path, json.dumps(data) if data is not None else None, headers)
                        response = conn.getresponse()
                        require(response.status == status)
                        return json.loads(response.read() or b"{}")
                    finally:
                        conn.close()

                info = request("GET", "status", 200)
                require(info["version"] == VERSION and info["protocol"] == 1 and
                        "advanced-check" in info["features"] and "reconstruction-check" in info["features"]
                        and "dense-reconstruction" in info["features"])
                request("GET", "jobs", 401)
                token = request("POST", "pair", 200, {"code": bridge.pair_code(), "account": "demo"})["token"]
                require(request("GET", "jobs", 200, token=token)["jobs"][0]["id"] == job)
                request("POST", "logout", 204, token=token)
                request("GET", "jobs", 401, token=token)
            finally:
                bridge.close()
        stage = 16
        background_priority()()
        return 0
    except Exception:
        if not getattr(sys, "frozen", False):
            raise
        return stage
