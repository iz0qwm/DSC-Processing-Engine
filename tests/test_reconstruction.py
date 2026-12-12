import hashlib
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from dsc_engine import reconstruction as R
from dsc_engine import reconstruction_reference as frames
from dsc_engine.reconstruction_export import enu_to_wgs84
from dsc_engine.engine import Engine, file_stamp
from dsc_engine.reconstruction_store import stage_image
from dsc_engine.reconstruction_worker import POINT_FORMAT, export_model


class ReconstructionTests(unittest.TestCase):
    def test_hash_and_exif_rotation(self):
        with tempfile.TemporaryDirectory() as work:
            path, target = (Path(work) / filename for filename in ("source.jpg", "stage.jpg"))
            orientation = Image.Exif()
            orientation[274] = 6
            Image.new("RGB", (40, 20), "orange").save(path, exif=orientation)
            original = path.read_bytes()
            photo = {"sha256": hashlib.sha256(original).hexdigest(),
                     "metadata": {"calibratedFocalLengthPx": {"value": 28},
                                  "calibratedOpticalCenterXPx": {"value": 17},
                                  "calibratedOpticalCenterYPx": {"value": 9}}}
            result = stage_image(path, file_stamp(path), photo, target, threading.Event())
            self.assertEqual(result, ((20, 40), 6, "primary-frame-rendered"))
            self.assertEqual(path.read_bytes(), original)
            with Image.open(target) as staged:
                self.assertEqual(staged.size, (20, 40))
                self.assertNotIn(274, staged.getexif())
            self.assertEqual(R.intrinsics(photo, result[0], result[1])["parameters"], [28, 11, 17, 0])
            with self.assertRaises(ValueError):
                stage_image(path, file_stamp(path), {"sha256": "bad"}, target, threading.Event())

    def test_pair_candidates_only_reference_prepared_images(self):
        images = [{"id": str(i), "file": f"stage-{i}", "source": "a", "gps": None} for i in range(50)]
        rapid = R.configure("rapid")
        baseline, _, _ = R.matching_pairs(images, rapid)
        pairs, reused, added = R.matching_pairs(images, rapid, [("0", "49"), ("3", "50"), ("1", "1")])
        self.assertEqual((reused, added), (1, 1))
        self.assertEqual(len(pairs), len(baseline) + 1)
        self.assertEqual(len(R.matching_pairs(images, R.configure("deep"))[0]), 1225)

    def test_inventory_tracks_missing_excluded_and_duplicate_sources(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            first, second, staged = [root / name for name in ("first", "second", "staged")]
            for directory in (first, second, staged):
                directory.mkdir()
            Image.new("RGB", (480, 360), "green").save(first / "same.jpg")
            Image.new("RGB", (480, 360), "blue").save(second / "missing.jpg")
            Image.new("RGB", (480, 360), "orange").save(second / "excluded.jpg")
            shutil.copyfile(first / "same.jpg", second / "same.jpg")
            engine = Engine(root / "catalog")
            jobs = [engine.create(folder, owner="owner") for folder in (first, second)]
            for job in jobs:
                engine.run(job, threading.Event())
            exclude = next(p["id"] for p in engine.report(jobs[1])["photos"] if p["name"] == "excluded.jpg")
            (second / "missing.jpg").rename(second / "moved.jpg")
            manifest, prepared = engine.reconstruction._inventory(
                {"id": jobs[0], "sources": jobs, "config": {"excluded": [exclude]}}, staged, threading.Event())
            self.assertEqual(len(prepared), 1)
            self.assertEqual(len({entry["id"] for entry in manifest}), 4)
            self.assertEqual({entry["state"] for entry in manifest},
                             {"prepared", "duplicate", "changed-or-unavailable", "excluded"})
            plan = engine.reconstruction.preview(jobs[0], "owner", {"sources": jobs[1:], "excluded": [exclude]})
            self.assertEqual(plan["pairCounts"]["total"], 0)
            self.assertEqual(plan["sources"][0]["title"], "first")
            self.assertEqual(plan["sources"][0]["included"], 1)
            self.assertEqual(plan["sources"][1]["excluded"], ["excluded.jpg"])
            self.assertEqual(plan["sources"][1]["unavailable"], 1)
            self.assertEqual(plan["sources"][1]["duplicates"], 1)
            duplicate = next(entry for entry in manifest if entry["state"] == "duplicate")
            self.assertEqual(duplicate["duplicateOf"], prepared[0]["id"])

    def test_nadir_frame_and_metric_preserve_scale_and_chirality(self):
        origin = [12., 42., 0.]
        grid = [[x, y, 0.] for x in (0., 25., 50.) for y in (0., 25., 50.)]
        rotation = frames.basis(np.array([2., 3., 1.]), np.array([-3., 2., 0.]))
        cameras = [{"photo": str(i), "source": "area", "center": (np.array(p) / 2.5 @ rotation).tolist(),
                    "direction": (np.array([0., 0., -1.]) @ rotation).tolist(),
                    "up": (np.array([0., 1., 0.]) @ rotation).tolist(),
                    "gps": dict(zip(("longitude", "latitude"), enu_to_wgs84(p, origin)[:2])) | {"heights": {}}}
                   for i, p in enumerate(grid)]
        model = {"cameras": cameras, "bounds": {"center": [0., 0., 0.]},
                 "cameraReference": R.compare_gps(cameras)}
        available = frames.references(model, {str(i): -90. for i in range(len(grid))})["available"]
        self.assertEqual(set(available), {"local", "orientated", "horizontal", "metric"})
        for value in available.values():
            self.assertAlmostEqual(np.linalg.det(value["rotation"]), 1., places=9)
        frame = available["horizontal"]
        self.assertAlmostEqual(frame["scale"], 2.5, places=5)
        self.assertLess(float(np.median(np.asarray([c["direction"] for c in cameras]) @ np.asarray(frame["rotation"])[:, 2])), -.99)
        origin = frame["geographicOrigin"]
        expected = [R.enu([*enu_to_wgs84(point, [12., 42., 0.])[:2], 0], origin)[:2] for point in grid]
        np.testing.assert_allclose(frames.transform(frame, [c["center"] for c in cameras])[:, :2], expected, atol=.001)
        no_attitude = frames.references(model, {})["available"]
        self.assertNotIn("horizontal", no_attitude)
        self.assertNotIn("enu", no_attitude)

    def test_relative_heights_create_local_metric_frame_only_with_known_reference(self):
        origin = [12., 42., 0.]
        matrix = frames.basis(np.array([1., 2., 4.]), np.array([-2., 1., 0.]))
        cameras = []
        targets = np.asarray([[x, y, z] for x in (0., 20.) for y in (0., 25.) for z in (5., 35.)])
        for i, xyz in enumerate(targets):
            lon, lat, _ = enu_to_wgs84([xyz[0], xyz[1], 0.], origin)
            cameras.append({"photo": str(i), "source": "area", "center": (xyz @ matrix / 3).tolist(),
                            "gps": {"longitude": lon, "latitude": lat,
                                    "heights": {"relativeAltitudeM": {"value": xyz[2].item(),
                                                                       "reference": "takeoff_relative"}}}})
        reference = frames.relative(cameras)
        self.assertAlmostEqual(reference["scale"], 3., places=6)
        self.assertNotIn("geographicOrigin", reference)
        np.testing.assert_allclose(frames.transform(reference, [row["center"] for row in cameras]), targets, atol=.001)
        for row in cameras:
            row["gps"]["heights"]["relativeAltitudeM"]["reference"] = "unknown"
        self.assertIsNone(frames.relative(cameras))

    @unittest.skipUnless(R.available(), "PyCOLMAP is optional")
    def test_cancelled_worker_does_not_publish_artifacts(self):
        with tempfile.TemporaryDirectory() as work:
            root, stop, children = Path(work), threading.Event(), []
            photos = root / "photos"
            photos.mkdir()
            Image.new("RGB", (480, 360), "green").save(photos / "capture.jpg")
            engine = Engine(root / "catalog")
            job = engine.create(photos, owner="owner")
            engine.run(job, stop)
            run = engine.reconstruction.start(job, "owner", {})
            popen = subprocess.Popen

            def start_then_cancel(*args, **kwargs):
                child = popen(*args, **kwargs)
                children.append(child)
                stop.set()
                return child

            with patch.object(subprocess, "Popen", side_effect=start_then_cancel):
                engine.reconstruction.run(run, stop)
            self.assertEqual(engine.reconstruction.get(run)["status"], "cancelled")
            self.assertFalse((engine.reconstruction.root / run).exists())
            self.assertIsNotNone(children[0].poll())

    def test_wgs84_enu_and_fit_inlier_rejection(self):
        point = np.array([12., 42., 100.])
        np.testing.assert_allclose(R.enu(point, point), [0, 0, 0])
        np.testing.assert_allclose(R.enu(point + [0, 0, 10.], point), [0, 0, 10], atol=1e-8)
        rng = np.random.default_rng(16)
        source = rng.normal(size=(30, 3)) * 20
        rot = np.array([[0, -1, 0], [1, 0, 0], [0, 0, 1]])
        expected = 1.8 * source @ rot + [10, 20, 30]
        measured = expected.copy()
        measured[7] += [400, 200, -75]
        s, r, t, residuals, fit, _ = R.robust_similarity(source, measured)
        self.assertEqual(fit.sum(), 29)
        self.assertFalse(fit[7])
        self.assertAlmostEqual(s, 1.8)
        np.testing.assert_allclose(s * source @ r + t, expected, atol=1e-8)
        self.assertLess(float(residuals[fit].max()), 1e-8)

    def test_horizontal_comparison_does_not_assign_vertical_datum(self):
        refs = [[12 + dx / 1000, 42 + dy / 1000, 0] for dx, dy in [(0, 0), (1, 0), (0, 1), (2, 1), (1, 2)]]
        cams = [{"photo": str(i), "source": "job", "center": center.tolist(), "gps": {"longitude": ref[0],
                "latitude": ref[1], "heights": {"relativeAltitudeM": {"value": 45}}}}
                for i, (ref, center) in enumerate(zip(refs, R.enu(refs, refs[0]) / 2))]
        fit = R.compare_gps(cams)
        self.assertEqual(fit["type"], "horizontal-diagnostic")
        self.assertIsNone(fit["verticalDatum"])
        self.assertEqual(fit["fitInliers"], 5)
        self.assertLess(fit["rmseFitInliersM"], .001)
        self.assertEqual(R.compare_gps([cam | {"gps": None} for cam in cams])["type"], "sfm-local")
        self.assertEqual(POINT_FORMAT.itemsize, 28)

    def test_alignment_with_explicit_ellipsoid_heights(self):
        refs = [[12 + dx / 1000, 42 + dy / 1000, height]
                for dx, dy, height in [(0, 0, 105), (1, 0, 80), (0, 1, 130), (2, 1, 95), (1, 2, 108)]]
        cams = [{"photo": str(i), "source": "job", "center": center.tolist(), "gps": {"longitude": ref[0],
                "latitude": ref[1], "heights": {"gpsAltitudeM": {"value": ref[2], "unit": "m",
                                                                 "reference": "wgs84_ellipsoid"}}}}
                for i, (ref, center) in enumerate(zip(refs, R.enu(refs, refs[0]) / 2))]
        fit = R.compare_gps(cams)
        self.assertEqual(fit["type"], "wgs84-enu-similarity")
        self.assertAlmostEqual(fit["scale"], 2)
        self.assertLess(fit["rmseFitInliersM"], 1e-8)

    @unittest.skipUnless(R.available(), "PyCOLMAP is optional")
    def test_native_triangulation_with_known_poses_and_export(self):
        import pycolmap as C

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            target = root / "triangulated"
            target.mkdir()
            database = root / "matches.sqlite3"
            db = C.Database.open(database)
            try:
                options = C.SyntheticDatasetOptions(num_rigs=1, num_frames_per_rig=4, num_points3D=48)
                known = C.synthesize_dataset(options, db)
            finally:
                db.close()
            mapping = C.IncrementalPipelineOptions()
            mapping.extract_colors = False
            mapping.num_threads = 2
            for img in known.images.values():
                Image.new("RGB", (1024, 768), (90, 130, 170)).save(root / img.name)
            model = C.triangulate_points(known, database, root, target, clear_points=True, options=mapping)
            self.assertGreater(model.num_points3D(), 15)
            prepared = {img.name: {"id": img.name, "source": "fixture", "name": img.name, "gps": None, "intrinsics": {}}
                        for img in model.images.values()}
            with closing(sqlite3.connect(":memory:")) as points:
                points.execute("CREATE TABLE points(model INTEGER, id INTEGER, data TEXT NOT NULL)")
                result = export_model(0, model, root, prepared, points)
                self.assertEqual(points.execute("SELECT COUNT(*) FROM points").fetchone()[0], model.num_points3D())
            self.assertTrue((root / "models/0/points-local.ply").is_file())
            self.assertEqual(result["cameraReference"]["type"], "sfm-local")
            self.assertLess(result["reprojectionPx"]["p95"], 1e-4)
            camera = result["cameras"][0]
            transform = camera["worldToCamera"]
            np.testing.assert_allclose(np.asarray(transform["matrix"]) @ camera["center"] +
                                       transform["translation"], [0, 0, 0], atol=1e-10)
            self.assertAlmostEqual(np.linalg.norm(transform["quaternionXyzw"]), 1)
