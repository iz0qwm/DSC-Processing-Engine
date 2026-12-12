import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from dsc_engine import Cancelled, dense
from dsc_engine.engine import Engine


class DenseTests(unittest.TestCase):
    def test_missing_optional_dependencies_and_idle_memory(self):
        with tempfile.TemporaryDirectory() as work:
            with patch.object(dense.importlib.util, "find_spec", return_value=None):
                self.assertIn("pycolmap", dense.capability(work)["reason"])
            with patch.object(dense.importlib.util, "find_spec", return_value=True), patch.object(dense, "memory", return_value=(8_000_000_000, 10)):
                self.assertIn("RAM", dense.capability(work)["reason"])

    def test_interrupted_jobs_are_preserved(self):
        with tempfile.TemporaryDirectory() as work:
            engine = Engine(work)
            with engine.connect() as db:
                db.execute("INSERT INTO dense_runs VALUES ('run','anchor','test',0,'{}','running','a','a','{}',NULL)")
            self.assertEqual(Engine(work).dense.get("run")["status"], "interrupted")
            with self.assertRaises(FileNotFoundError):
                engine.dense.artifact(engine.dense.get("run"), "dense.ply")

    @unittest.skipUnless(all(dense.importlib.util.find_spec(m) for m in ("cv2", "numpy")), "OpenCV optional")
    def test_plane_sweep_depth_fusion_and_ply(self):
        import cv2
        import numpy as np

        h, w, focal, z = 94, 120, 110., 4.
        center = np.random.default_rng(42).integers(0, 256, (h, w, 3), dtype=np.uint8)
        k = np.array([[focal, 0, w / 2], [0, focal, h / 2], [0, 0, 1.]])
        mask = np.ones((h, w), np.uint8)
        translations = (-.21, 0., .22)
        views = {}
        for i, t in enumerate(translations):
            image = cv2.warpAffine(center, np.array([[1., 0, focal * t / z], [0, 1., 0]]), (w, h))
            views[i] = dense.View(i, k, np.eye(3), np.array([t, 0., 0.]), image, mask, (3., 5.), [j for j in range(3) if j != i])
        stop = threading.Event()
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home)
            for i, view in views.items():
                depth = dense.depth_map(view, [views[j] for j in view.neighbors], 56, stop)
                self.assertGreater((depth > 0).sum(), 5000)
                self.assertLess(float(np.median(np.abs(depth[depth > 0] - z))), .06)
                np.save(folder / f"{i}.npy", depth)
            cloud, colors, counts, _ = dense.fuse(folder, views, stop, lambda *_: None)
            self.assertGreater(len(cloud), 3000)
            self.assertGreaterEqual(counts.min(), 2)
            self.assertLess(float(np.median(np.abs(cloud[:, 2] - z))), .06)
            dense.write_ply(folder / "test.ply", cloud, colors, counts)
            header, points = (folder / "test.ply").read_bytes().split(b"end_header\n")
            self.assertIn(f"element vertex {len(cloud)}".encode(), header)
            self.assertEqual(len(points), len(cloud) * 16)
            with zipfile.ZipFile(folder / "test.zip", "w") as archive:
                archive.write(folder / "test.ply", "test.ply")
                self.assertIsNone(archive.testzip())
        stop.set()
        with self.assertRaises(Cancelled):
            dense.depth_map(views[1], [views[0], views[2]], 56, stop)
