"""Read JPEG metadata without modifying the input or inferring flight geometry."""

import math
from datetime import datetime
from xml.etree import ElementTree

from PIL import ExifTags

DJI = "{http://www.dji.com/drone-dji/1.0/}"
DJI_NUMBERS = {
    "absoluteAltitudeM": ("AbsoluteAltitude", "m", "dji_absolute_unspecified_datum"),
    "relativeAltitudeM": ("RelativeAltitude", "m", "takeoff_relative"),
    "aircraftYawDeg": ("FlightYawDegree", "deg", "dji_native"),
    "aircraftPitchDeg": ("FlightPitchDegree", "deg", "dji_native"),
    "aircraftRollDeg": ("FlightRollDegree", "deg", "dji_native"),
    "gimbalYawDeg": ("GimbalYawDegree", "deg", "dji_native"),
    "gimbalPitchDeg": ("GimbalPitchDegree", "deg", "dji_native"),
    "gimbalRollDeg": ("GimbalRollDegree", "deg", "dji_native"),
    "flightXSpeedMps": ("FlightXSpeed", "m/s", "dji_native"),
    "flightYSpeedMps": ("FlightYSpeed", "m/s", "dji_native"),
    "flightZSpeedMps": ("FlightZSpeed", "m/s", "dji_native"),
    "calibratedFocalLengthPx": ("CalibratedFocalLength", "px", "dji_native"),
    "calibratedOpticalCenterXPx": ("CalibratedOpticalCenterX", "px", "dji_native"),
    "calibratedOpticalCenterYPx": ("CalibratedOpticalCenterY", "px", "dji_native"),
    "rtkStdLatitudeM": ("RtkStdLat", "m", "dji_native"),
    "rtkStdLongitudeM": ("RtkStdLon", "m", "dji_native"),
    "rtkStdAltitudeM": ("RtkStdHgt", "m", "dji_native"),
    "rtkFlag": ("RtkFlag", None, "dji_native"),
}
EXIF_NUMBERS = {
    "iso": (34855, None), "exposureS": (33434, "s"),
    "fNumber": (33437, None), "focalLengthMm": (37386, "mm"),
    "focalLength35mmEquivalentMm": (41989, "mm"),
}


def finite_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def text(value):
    return value.strip("\x00 ")[:250] if isinstance(value, str) and value.strip("\x00 ") else None


def entry(value, source, tag, unit=None, reference=None):
    data = {"value": value, "state": "recorded", "source": source, "tag": tag}
    if unit:
        data["unit"] = unit
    if reference:
        data["reference"] = reference
    return data


def gps_angle(parts, hemisphere, positive, negative, limit):
    if hemisphere not in (positive, negative) or not isinstance(parts, (tuple, list)) or len(parts) != 3:
        return None
    degrees, minutes, seconds = map(finite_number, parts)
    if any(value is None for value in (degrees, minutes, seconds)):
        return None
    if degrees < 0 or not 0 <= minutes < 60 or not 0 <= seconds < 60:
        return None
    angle = degrees + minutes / 60 + seconds / 3600
    return (-angle if hemisphere == negative else angle) if angle <= limit else None


def capture_time(raw, offset=None, fraction=None, *, exif=False):
    if not text(raw):
        return None
    try:
        if exif:
            value = datetime.strptime(text(raw), "%Y:%m:%d %H:%M:%S").isoformat()
            if text(fraction) and text(fraction).isascii() and text(fraction).isdigit():
                value += "." + text(fraction)[:6]
            if text(offset) and len(text(offset)) == 6 and text(offset)[0] in "+-" and text(offset)[3] == ":":
                hours, minutes = map(int, text(offset)[1:].split(":"))
                if 0 <= hours < 24 and 0 <= minutes < 60:
                    value += text(offset)
            parsed = datetime.fromisoformat(value)
        else:
            value = text(raw)
            if len(value) < 19 or value[10] not in "T ":
                return None
            parsed = datetime.fromisoformat(value)
        return parsed.isoformat(), "offset_recorded" if parsed.tzinfo else "local_time_offset_unknown"
    except ValueError:
        return None


def read_xmp(image, warnings):
    packet = image.info.get("xmp")
    if not packet:
        return {}
    if isinstance(packet, bytes):
        packet = packet.decode("utf-8-sig", errors="replace")
    if "<!DOCTYPE" in packet or "<!ENTITY" in packet or len(packet) > 256_000:
        warnings.append("xmp_unreadable")
        return {}
    try:
        root = ElementTree.fromstring(packet)
    except (ElementTree.ParseError, ValueError):
        warnings.append("xmp_unreadable")
        return {}
    tags = {}
    for element in root.iter():
        tags.update(element.attrib)
        if len(element) == 0 and text(element.text):
            tags[element.tag] = text(element.text)
    return tags


def read_metadata(image):
    metadata = {"widthPx": entry(image.width, "jpeg", "width", "px"),
                "heightPx": entry(image.height, "jpeg", "height", "px")}
    warnings = []

    def put(key, value, source, tag, unit=None, reference=None, *, present=False):
        if value is not None:
            metadata[key] = entry(value, source, tag, unit, reference)
        elif present:
            warnings.append(f"invalid_{key}")

    try:
        exif = image.getexif()
        exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
        gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
    except (ValueError, SyntaxError, OSError, TypeError, IndexError, KeyError, OverflowError, ZeroDivisionError):
        exif, exif_ifd, gps = {}, {}, {}
        warnings.append("exif_unreadable")
    tags = read_xmp(image, warnings)
    tiff = "{http://ns.adobe.com/tiff/1.0/}"
    xmp_exif = "{http://ns.adobe.com/exif/1.0/}"
    for key, code, name in (("make", 271, "Make"), ("cameraModel", 272, "Model")):
        put(key, text(exif.get(code)), "exif", name)
        if key not in metadata:
            put(key, text(tags.get(tiff + name)), "xmp", name)
    put("droneModel", text(tags.get(DJI + "DroneModel")), "dji_xmp", "DroneModel")
    put("lensModel", text(exif_ifd.get(42036)), "exif", "LensModel")
    orientation = exif.get(274)
    put("orientation", orientation if orientation in range(1, 9) else None, "exif", "Orientation")
    for key, (code, unit) in EXIF_NUMBERS.items():
        raw = exif_ifd.get(code, exif.get(code))
        value = finite_number(raw)
        put(key, value if value is not None and value > 0 else None, "exif", str(code), unit, present=raw is not None)

    raw_date = exif_ifd.get(36867, exif.get(36867))
    captured = capture_time(raw_date, exif_ifd.get(36881), exif_ifd.get(37521), exif=True)
    if captured:
        put("capturedAt", captured[0], "exif", "DateTimeOriginal", reference=captured[1])
    else:
        if raw_date is not None:
            warnings.append("invalid_capturedAt")
        for namespace, name in ((xmp_exif, "DateTimeOriginal"), ("{http://ns.adobe.com/xap/1.0/}", "CreateDate")):
            captured = capture_time(tags.get(namespace + name))
            if captured:
                put("capturedAt", captured[0], "xmp", name, reference=captured[1])
                break

    # Read a complete coordinate pair from a single source. Preserve declared datum.
    datum = text(gps.get(18)) or "exif_gps_datum_unspecified"
    lat = gps_angle(gps.get(2), gps.get(1), "N", "S", 90)
    lon = gps_angle(gps.get(4), gps.get(3), "E", "W", 180)
    if lat is not None and lon is not None:
        put("latitude", lat, "exif", "GPSLatitude", "deg", datum)
        put("longitude", lon, "exif", "GPSLongitude", "deg", datum)
    else:
        if any(key in gps for key in (1, 2, 3, 4)):
            warnings.append("invalid_exif_coordinates")
        lng_tag = "GpsLongitude" if DJI + "GpsLongitude" in tags else "GpsLongtitude"
        lat, lon = (finite_number(tags.get(DJI + name)) for name in ("GpsLatitude", lng_tag))
        if lat is not None and lon is not None and abs(lat) <= 90 and abs(lon) <= 180:
            if (lat, lon) != (0, 0):
                put("latitude", lat, "dji_xmp", "GpsLatitude", "deg", "dji_gps_datum_unspecified")
                put("longitude", lon, "dji_xmp", lng_tag, "deg", "dji_gps_datum_unspecified")
            else:
                warnings.append("dji_zero_coordinates_unconfirmed")
        elif DJI + "GpsLatitude" in tags or DJI + lng_tag in tags:
            warnings.append("invalid_dji_coordinates")

    altitude = finite_number(gps.get(6))
    altitude_ref = gps.get(5)
    if altitude_ref in (b"\x00", b"\x01"):
        altitude_ref = int.from_bytes(altitude_ref, "big")
    if altitude is not None and altitude >= 0 and altitude_ref in (0, 1):
        put("gpsAltitudeM", -altitude if altitude_ref else altitude, "exif", "GPSAltitude", "m", "exif_gps_sea_level_reference")
    elif 5 in gps or 6 in gps:
        warnings.append("invalid_gpsAltitudeM")
    speed = finite_number(gps.get(13))
    speed_factors = {"K": 1 / 3.6, "M": 0.44704, "N": 1852 / 3600}
    factor = speed_factors.get(gps.get(12)) if isinstance(gps.get(12), str) else None
    if speed is not None and speed >= 0 and factor is not None:
        put("gpsSpeedMps", speed * factor, "exif", "GPSSpeed", "m/s", "unit_converted")
    elif 12 in gps or 13 in gps:
        warnings.append("invalid_gpsSpeedMps")

    for key, (tag, unit, reference) in DJI_NUMBERS.items():
        raw = tags.get(DJI + tag)
        number = finite_number(raw)
        if number is not None:
            if unit == "deg" and abs(number) > 360:
                number = None
            if (key.startswith("rtkStd") and number < 0) or (key == "calibratedFocalLengthPx" and number <= 0):
                number = None
        put(key, number, "dji_xmp", tag, unit, reference, present=raw is not None)
    return metadata, warnings
