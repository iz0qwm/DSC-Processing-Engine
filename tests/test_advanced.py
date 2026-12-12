import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageFilter

from dsc_engine import advanced as A
from dsc_engine.engine import Engine


@unittest.skipUnless(A.available(), "OpenCV with ORB, SIFT and USAC")
class AdvancedTests(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(108)
        gray = np.uint8(rng.integers(10, 245, (480, 640)))
        self.texture = np.asarray(Image.fromarray(gray).filter(ImageFilter.GaussianBlur(1.0)))
        A.cv2.setRNGSeed(24)

    def test_features_and_transformed_texture(self):
        moved = A.cv2.warpAffine(self.texture, A.cv2.getRotationMatrix2D((320, 240), 7, .94), (640, 480))
        for preset, dtype in [("rapid", np.uint8), ("deep", np.float32)]:
            cfg = A.configure(preset)
            a, da = A.detect(self.texture, cfg)
            b, db = A.detect(moved, cfg)
            self.assertEqual(da.dtype, dtype)
            self.assertGreater(len(a), 250)
            self.assertLessEqual(len(a), cfg.max_points)
            self.assertGreater(A.distribution(a[:, :2], 640, 480)["occupied"], .75)
            result, matches = A.measure_pair(({"size": [640, 480]}, a, da), ({"size": [640, 480]}, b, db), cfg)
            self.assertGreater(result["inliers"], 30)
            self.assertIn("homography_dominant", result["flags"])
            self.assertIn(result["class"], ("weak", "ambiguous"))
            self.assertTrue(all(0 <= p <= 1 for row in matches for p in row[:4]))

    def test_epipolar_with_outliers_and_degeneracy(self):
        rng = np.random.default_rng(112)
        objects = rng.uniform((-1.5, -1.1, 3.2), (1.5, 1.1, 7), size=(120, 3))

        def image(point):
            return (point[:, :2] / point[:, 2, None]) * 1050 + (520, 380)

        p = image(objects)
        q = image(objects + [-.4, .02, .10])
        q[:20] = rng.uniform((170, 140), (850, 620), size=(20, 2))
        result, inliers = A.verify(p, q, (1040, 760), (1040, 760), A.configure())
        self.assertEqual(result["class"], "robust")
        self.assertEqual(result["model"]["metric"], "sqrt_sampson_px")
        self.assertGreater(int(inliers[20:].sum()), 92)
        self.assertLess(int(inliers[:20].sum()), 5)
        line = np.column_stack((np.arange(100, 440), np.arange(60, 400)))
        degenerate, _ = A.verify(line, line + 8, (640, 480), (640, 480), A.configure())
        self.assertNotEqual(degenerate["class"], "robust")

    def test_candidate_reasons_and_cross_acquisition_without_gps(self):
        nodes = [{"id": f"p{i}", "job": str(i // 14), "path": str(i), "photo": {}, "geo": None} for i in range(28)]
        cfg = A.configure(sequence=1)
        pairs = A.candidate_pairs(nodes, cfg, {"p0": [0, 0, 4, 4], "p26": [2, 2, 5, 5]})
        self.assertLess(len(pairs), 80)
        self.assertTrue(any("group_boundary" in reason for _, _, reason in pairs))
        self.assertTrue(any("footprint_extent" in reason for _, _, reason in pairs))

    def test_cache_resume_ownership_and_native_coordinate_transform(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            db = Engine(root / "catalog")
            jobs = []
            for index in range(2):
                source = root / str(index)
                source.mkdir()
                for j in range(2):
                    image = np.roll(self.texture, 4 * (j + index * 2), axis=1)
                    exif = Image.Exif()
                    exif[274] = 6
                    Image.fromarray(image).save(source / f"capture{j}.jpg", exif=exif)
                job = db.create(source, owner="owner")
                db.run(job, threading.Event())
                jobs.append(job)
            with self.assertRaises(ValueError):
                db.advanced.start(jobs[0], "other", {"sources": jobs[1:]})
            run = db.advanced.start(jobs[0], "owner", {"sources": jobs[1:]})
            stop = threading.Event()
            stop.set()
            db.advanced.run(run, stop)
            self.assertEqual(db.advanced.get(run)["status"], "cancelled")
            db.advanced.run(run, threading.Event())
            loaded = Engine(root / "catalog").advanced.report(run, jobs[0])
            self.assertEqual(loaded["counts"]["candidates"], 6)
            self.assertGreater(loaded["counts"]["verified"], 0)
            image = loaded["nodes"][0]
            points = db.advanced.points(run, jobs[0], image["id"], 20)
            self.assertEqual(points["features"]["orientation"], 6)
            self.assertEqual(points["features"]["original"], [640, 480])
            with self.assertRaises(FileNotFoundError):
                db.advanced.report(run, jobs[1])
            edge = loaded["edges"][0]
            pair = db.advanced.pair(run, jobs[0], edge["a"], edge["b"], 20, "inliers")
            self.assertTrue(all(row[4] for row in pair["matches"]))
            fresh = db.advanced.start(jobs[0], "owner", {"sources": jobs[1:]})
            with patch.object(A, "extract", side_effect=AssertionError("cache missed")):
                db.advanced.run(fresh, threading.Event())
            self.assertEqual(db.advanced.report(fresh, jobs[0])["timing"]["featuresReused"], 4)
            self.assertEqual(db.advanced.report(fresh, jobs[0])["timing"]["matchesReused"], 6)
            db.advanced.clean()
            self.assertEqual(db.advanced.report(run, jobs[0])["counts"], loaded["counts"])
            self.assertGreater(db.report(jobs[0])["summary"]["photos"], 0)
            with self.assertRaises(FileNotFoundError):
                db.advanced.points(run, jobs[0], image["id"], 20)
