import csv
import json
import shutil
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageFilter, TiffImagePlugin

from dsc_engine import quality
from dsc_engine.engine import Engine, EngineBusy
from dsc_engine.quick_check import process_input, write_report


def textured(seed=4, shape=(256, 320)):
    rng = np.random.default_rng(seed)
    texture = rng.integers(25, 230, size=shape, dtype=np.uint8).astype(float)
    yy, xx = np.indices(shape)
    texture = texture * 0.62 + 20 * np.sin(xx / 13) + 20 * np.cos(yy / 17) + 45
    return Image.fromarray(texture.clip(0, 255).astype(np.uint8))


def sample_metadata(xmp_fields):
    attrs = " ".join(f'drone-dji:{key}="{value}"' for key, value in xmp_fields.items())
    return (f'<x:xmpmeta xmlns:x="adobe:ns:meta/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
            f'xmlns:drone-dji="http://www.dji.com/drone-dji/1.0/"><rdf:RDF><rdf:Description {attrs}/>'
            f'</rdf:RDF></x:xmpmeta>').encode()


class QuickCheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.input = self.root / "private_drone_images"
        self.input.mkdir()
        self.engine = Engine(self.root / "data")
        self.stop = threading.Event()

    def save(self, name, image=None, **options):
        path = self.input / name
        (image if image is not None else textured()).save(path, "JPEG", quality=94, **options)
        return path

    def analyze(self):
        identifier = self.engine.create(self.input)
        self.assertEqual(self.engine.run(identifier, self.stop), "completed")
        return self.engine.report(identifier)

    def inspect(self, path):
        return process_input(path, self.stop, quality.Settings())

    def test_reads_exif_and_xmp_with_provenance(self):
        exif = Image.Exif()
        exif[271], exif[272] = "DJI", "DEMO-Camera"
        exif[34665] = {36867: "2026:12:05 10:11:12", 36881: "+01:00", 37521: "250", 34855: 100,
                       33434: TiffImagePlugin.IFDRational(1, 800)}
        exif[34853] = {1: "S", 2: (42, 30, 0), 3: "E", 4: (12, 27, 0), 5: b"\x01", 6: 5,
                       12: "K", 13: 36, 18: "WGS-84"}
        xmp = sample_metadata({"GpsLatitude": "99", "GpsLongitude": "12.4", "FlightYawDegree": "-20",
                               "GimbalPitchDegree": "-90", "RelativeAltitude": "+0.00", "AbsoluteAltitude": "+130.2",
                               "RtkFlag": "50", "FlightXSpeed": "3.4", "CalibratedFocalLength": "3600"})
        metadata = self.inspect(self.save("metadata.jpg", exif=exif, xmp=xmp))["metadata"]
        self.assertEqual(metadata["latitude"]["value"], -42.5)
        self.assertEqual(metadata["latitude"]["source"], "exif")
        self.assertEqual(metadata["gpsAltitudeM"]["value"], -5)
        self.assertEqual(metadata["gpsSpeedMps"]["value"], 10)
        self.assertEqual(metadata["capturedAt"]["value"], "2026-12-05T10:11:12.250000+01:00")
        self.assertAlmostEqual(metadata["exposureS"]["value"], 1 / 800)
        self.assertEqual(metadata["relativeAltitudeM"]["reference"], "takeoff_relative")
        self.assertEqual(metadata["relativeAltitudeM"]["value"], 0)
        self.assertEqual(metadata["gimbalPitchDeg"]["source"], "dji_xmp")
        self.assertEqual(metadata["calibratedFocalLengthPx"]["unit"], "px")
        self.assertEqual(metadata["rtkFlag"]["value"], 50)
        self.assertNotIn("droneModel", metadata)

    def test_missing_and_invalid_metadata(self):
        metadata = self.inspect(self.save("missing.jpg"))["metadata"]
        self.assertEqual(set(metadata), {"widthPx", "heightPx"})
        xmp = sample_metadata({"GpsLatitude": "42.01", "GpsLongtitude": "12.45", "RtkStdLat": "-1",
                               "GimbalPitchDegree": "480", "RelativeAltitude": "NaN", "DroneModel": "DEMO-UAS"})
        photo = self.inspect(self.save("invalid.jpg", xmp=xmp))
        self.assertEqual(photo["metadata"]["longitude"]["value"], 12.45)
        self.assertEqual(photo["metadata"]["droneModel"]["value"], "DEMO-UAS")
        self.assertEqual(set(photo["metadataWarnings"]), {"invalid_rtkStdLatitudeM", "invalid_gimbalPitchDeg", "invalid_relativeAltitudeM"})
        photo = self.inspect(self.save("malformed.jpg", xmp=b"<unclosed"))
        self.assertIn("xmp_unreadable", photo["metadataWarnings"])

    def test_photo_duplicates_are_distinct(self):
        source = self.save("01.jpg")
        shutil.copyfile(source, self.input / "02.jpg")
        textured().save(self.input / "03.jpg", "JPEG", quality=91)
        self.save("04.jpg", textured(90))
        report = self.analyze()
        original, copy, near, different = report["photos"]
        self.assertEqual(copy["flags"], [{"code": "exact_duplicate", "status": "warning", "relatedPhotoId": original["id"]}])
        self.assertIn({"code": "near_duplicate", "status": "warning", "relatedPhotoId": original["id"]}, near["flags"])
        self.assertNotEqual(near["sha256"], original["sha256"])
        self.assertNotIn("near_duplicate", [flag["code"] for flag in different["flags"]])

    def test_blurred_and_directional_outlier(self):
        # A directional box convolution approximates horizontal smear, while the
        # Gaussian fixture defocuses both directions.
        for seed in range(7):
            self.save(f"sharp-{seed}.jpg", textured(seed))
        source = textured(22)
        self.save("blur.jpg", source.filter(ImageFilter.GaussianBlur(radius=2)))
        pixels = np.asarray(source).astype(float)
        padded = np.pad(pixels, ((0, 0), (5, 5)), mode="edge")
        smeared = sum(padded[:, offset:offset + pixels.shape[1]] for offset in range(11)) / 11
        self.save("motion.jpg", Image.fromarray(smeared.astype(np.uint8)))
        photos = {photo["name"]: photo for photo in self.analyze()["photos"]}
        self.assertLess(photos["blur.jpg"]["metrics"]["sharpness"], photos["sharp-0.jpg"]["metrics"]["sharpness"])
        self.assertIn("low_relative_sharpness", [flag["code"] for flag in photos["blur.jpg"]["flags"]])
        self.assertIn("directional_detail_loss", [flag["code"] for flag in photos["motion.jpg"]["flags"]])

    def test_dark_bright_flat_and_different_resolutions(self):
        self.save("dark.jpg", Image.new("L", (100, 100), 0))
        self.save("bright.jpg", Image.new("L", (100, 100), 255))
        self.save("flat.jpg", Image.new("L", (100, 100), 120))
        self.save("large.jpg", textured(shape=(520, 2080)))
        small = self.save("small.jpg", Image.new("L", (1, 2), 60))
        self.assertEqual(self.inspect(small)["integrity"], "ok")
        photos = {photo["name"]: photo for photo in self.analyze()["photos"]}
        self.assertIn("dark_clipping", [flag["code"] for flag in photos["dark.jpg"]["flags"]])
        self.assertIn("bright_clipping", [flag["code"] for flag in photos["bright.jpg"]["flags"]])
        self.assertEqual([flag["code"] for flag in photos["flat.jpg"]["flags"]], ["limited_texture"])
        large_metrics = photos["large.jpg"]["metrics"]
        self.assertEqual((large_metrics["analysisWidthPx"], large_metrics["analysisHeightPx"]), (1024, 256))
        self.assertEqual(sum(large_metrics["luminanceHistogram"]), 1024 * 256)
        self.assertEqual(photos["large.jpg"]["peerQuality"], "not_checked")

    def test_corrupt_and_truncated_jpeg(self):
        (self.input / "bad.jpg").write_bytes(b"not a jpeg")
        jpeg = self.save("incomplete.jpg")
        jpeg.write_bytes(jpeg.read_bytes()[:-512])
        self.save("good.jpg")
        report = self.analyze()
        self.assertEqual(report["summary"]["photosWithCriticalIssues"], 2)
        self.assertEqual(report["summary"]["outcome"], "review_for_reacquisition")

    def test_primary_mpo_frame_is_a_valid_jpeg_input(self):
        path = self.input / "primary.jpg"
        first = Image.new("RGB", (320, 256), (220, 220, 220))
        second = Image.new("RGB", (320, 256), (0, 0, 0))
        first.save(path, "MPO", save_all=True, append_images=[second])
        photo = self.inspect(path)
        self.assertEqual(photo["format"], "MPO")
        self.assertEqual(photo["integrity"], "ok")
        self.assertEqual(photo["frame"], {"index": 0, "count": 2})
        self.assertEqual(photo["metrics"]["darkFraction"], 0)

    def test_cancellation_resume_persistence_and_revalidation(self):
        for index in range(4):
            self.save(f"{index}.jpg", textured(index))
        job_id = self.engine.create(self.input)
        self.assertEqual(self.engine.run(job_id, self.stop, lambda count, *_: self.stop.set() if count == 2 else None), "cancelled")
        partial = self.engine.report(job_id)
        self.assertEqual(partial["summary"]["photos"], 2)
        self.assertEqual(partial["summary"]["outcome"], "incomplete")
        (self.input / "1.jpg").unlink()
        self.save("2.jpg", textured(111))
        self.stop.clear()
        fresh_engine = Engine(self.root / "data")
        with patch("dsc_engine.quick_check.process_input", wraps=process_input) as inspect:
            self.assertEqual(fresh_engine.run(job_id, self.stop), "completed")
        self.assertEqual([call.args[0].name for call in inspect.call_args_list], ["2.jpg", "3.jpg"])
        complete = fresh_engine.report(job_id)
        self.assertEqual(complete["summary"]["photos"], 3)
        self.assertEqual(complete["photos"][0]["id"], partial["photos"][0]["id"])

    def test_failure_and_worker_exclusion(self):
        self.save("good.jpg")
        job_id = self.engine.create(self.input)
        with self.engine.worker_lock():
            with self.assertRaises(EngineBusy):
                self.engine.run(job_id, self.stop)
        with patch("dsc_engine.quick_check.process_input", side_effect=RuntimeError("fixture")):
            with self.assertRaisesRegex(RuntimeError, "fixture"):
                self.engine.run(job_id, self.stop)
        self.assertEqual(self.engine.get(job_id)["status"], "failed")
        self.assertEqual(self.engine.run(job_id, self.stop), "completed")

    def test_offline_roundtrip_and_private_path(self):
        image = self.save("=example.jpg")
        data_before = image.read_bytes()
        nested = self.input / "private_nested_path"
        nested.mkdir()
        shutil.copyfile(image, nested / "nested.jpeg")
        (nested / "example.dng").write_bytes(b"Ignored")
        with patch.object(socket, "create_connection", side_effect=AssertionError("Offline")), \
             patch.object(socket, "socket", side_effect=AssertionError("Offline")):
            report = self.analyze()
            write_report(report, self.root / "report.json")
            write_report(report, self.root / "report.csv")
        self.assertEqual(image.read_bytes(), data_before)
        output = (self.root / "report.json").read_text(encoding="utf-8")
        self.assertEqual(json.loads(output), report)
        self.assertEqual(report["acquisition"]["title"], self.input.name)
        self.assertNotIn(json.dumps(str(self.input))[1:-1], output)
        self.assertNotIn(self.input.as_posix(), output)
        self.assertNotIn(nested.name, output)
        self.assertEqual(report["geometry"]["gsd"], "not_checked")
        with (self.root / "report.csv").open(encoding="utf-8-sig", newline="") as handle:
            self.assertEqual(next(csv.DictReader(handle))["name"], "'=example.jpg")
        with self.assertRaises(ValueError):
            write_report(report, self.root / "report.json")

    def test_empty_folder(self):
        report = self.analyze()
        self.assertEqual(report["summary"]["outcome"], "incomplete")
        self.assertEqual(report["summary"]["photos"], 0)

    def test_only_registered_modules_can_run(self):
        [module] = self.engine.capabilities()
        self.assertEqual(module["id"], "field-check.quick")
        self.assertIn(module["backend"], {"opencv", "numpy-fallback"})
        with self.assertRaisesRegex(ValueError, "Modulo di elaborazione non disponibile"):
            self.engine.create(self.input, module_id="not-installed")


if __name__ == "__main__":
    unittest.main()
