# Copyright 2027 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for geospatial file upload endpoints using pyogrio, shapely, and pyproj."""

import io
import json
import os
import zipfile

import numpy as np
import pyogrio
import pytest
import shapely
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.routes import file_upload


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(file_upload.router)
    return TestClient(app)


def _make_kml(name: str = "r1") -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<kml xmlns="http://www.opengis.net/kml/2.2">'
        "<Document><Placemark>"
        f"<name>{name}</name>"
        "<LineString><coordinates>-122.0,37.0,10 -122.1,37.1,20</coordinates></LineString>"
        "</Placemark></Document></kml>"
    ).encode("utf-8")


def _make_shapefile_zip(
    tmp_path,
    *,
    include_prj: bool = True,
    nested_prefix: str = "nested/subdir/",
    include_macosx_decoy: bool = False,
) -> bytes:
    shp_dir = tmp_path / "shp_src"
    shp_dir.mkdir(exist_ok=True)
    shp_path = shp_dir / "roads.shp"
    line = shapely.LineString([(-13580978.0, 4439106.7), (-13592109.9, 4453034.4)])
    pyogrio.raw.write(
        str(shp_path),
        geometry=np.array([shapely.to_wkb(line)], dtype=object),
        field_data=[np.array(["main"], dtype=object)],
        fields=["name"],
        crs="EPSG:3857",
        geometry_type="LineString",
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        if include_macosx_decoy:
            zf.writestr("__MACOSX/._roads.shp", b"not a real shapefile")
        for filename in sorted(os.listdir(shp_dir)):
            if not include_prj and filename.lower().endswith(".prj"):
                continue
            zf.write(shp_dir / filename, arcname=f"{nested_prefix}{filename}")
    return buf.getvalue()


def test_geojson_preview_and_process_mixed_types(client: TestClient) -> None:
    payload = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[-122.0, 37.0], [-122.1, 37.1]],
                },
                "properties": {
                    "s": "road",
                    "i": 7,
                    "nullable_i": 3,
                    "f": 1.5,
                    "b": True,
                    "dt": "2026-01-01T12:00:00Z",
                    "lst": [1, 2],
                    "nullf": None,
                },
            },
            {
                "type": "Feature",
                "geometry": None,
                "properties": {
                    "s": None,
                    "i": None,
                    "nullable_i": None,
                    "f": None,
                    "b": None,
                    "dt": None,
                    "lst": None,
                    "nullf": None,
                },
            },
        ],
    }
    raw_bytes = json.dumps(payload).encode("utf-8")

    preview = client.post(
        "/file-upload/preview-file",
        files={"file": ("routes.geojson", raw_bytes, "application/geo+json")},
    )
    assert preview.status_code == 200
    preview_data = preview.json()
    assert preview_data["success"] is True
    assert preview_data["feature_count"] == 2
    assert set(["s", "i", "nullable_i", "f", "b", "dt", "lst", "nullf"]).issubset(
        preview_data["available_properties"]
    )

    processed = client.post(
        "/file-upload/process-file",
        files={"file": ("routes.geojson", raw_bytes, "application/geo+json")},
    )
    assert processed.status_code == 200
    assert "NaN" not in processed.text
    assert "NaT" not in processed.text

    data = processed.json()
    assert data["success"] is True
    assert data["feature_count"] == 1
    props = data["features"][0]["properties"]
    assert props["s"] == "road"
    assert isinstance(props["s"], str)
    assert props["i"] == 7 and type(props["i"]) is int
    assert props["nullable_i"] == 3 and type(props["nullable_i"]) is int
    assert props["f"] == 1.5 and type(props["f"]) is float
    assert props["b"] is True and type(props["b"]) is bool
    assert isinstance(props["dt"], str) and props["dt"].startswith("2026-01-01")
    assert props["lst"] == [1, 2] and isinstance(props["lst"], list)
    assert "nullf" not in props
    assert "nullf" not in data["available_properties"]


def test_zipped_shapefile_nested_epsg3857_reprojected(client: TestClient, tmp_path) -> None:
    zip_bytes = _make_shapefile_zip(
        tmp_path,
        include_prj=True,
        nested_prefix="nested/subdir/",
        include_macosx_decoy=True,
    )

    preview = client.post(
        "/file-upload/preview-file",
        files={"file": ("roads.zip", zip_bytes, "application/zip")},
    )
    assert preview.status_code == 200
    assert preview.json()["feature_count"] == 1
    assert "name" in preview.json()["available_properties"]

    processed = client.post(
        "/file-upload/process-file",
        files={"file": ("roads.zip", zip_bytes, "application/zip")},
    )
    assert processed.status_code == 200
    data = processed.json()
    assert data["feature_count"] == 1
    feature = data["features"][0]
    assert feature["properties"]["name"] == "main"
    coords = feature["geometry"]["coordinates"]
    assert coords[0][0] == pytest.approx(-122.0, abs=1e-3)
    assert coords[0][1] == pytest.approx(37.0, abs=1e-3)
    assert coords[1][0] == pytest.approx(-122.1, abs=1e-3)
    assert coords[1][1] == pytest.approx(37.1, abs=1e-3)


def test_shapefile_missing_prj_projected_coords_returns_400(
    client: TestClient, tmp_path
) -> None:
    zip_bytes = _make_shapefile_zip(tmp_path, include_prj=False, nested_prefix="")

    processed = client.post(
        "/file-upload/process-file",
        files={"file": ("no_prj.zip", zip_bytes, "application/zip")},
    )
    assert processed.status_code == 400
    assert "Invalid coordinates detected" in processed.json()["detail"]


def test_kml_preview_and_process_3d(client: TestClient) -> None:
    kml_bytes = _make_kml("route-kml")

    preview = client.post(
        "/file-upload/preview-file",
        files={"file": ("route.kml", kml_bytes, "application/vnd.google-earth.kml+xml")},
    )
    assert preview.status_code == 200
    assert preview.json()["feature_count"] == 1
    assert "Name" in preview.json()["available_properties"]

    processed = client.post(
        "/file-upload/process-file",
        files={"file": ("route.kml", kml_bytes, "application/vnd.google-earth.kml+xml")},
    )
    assert processed.status_code == 200
    assert "NaN" not in processed.text
    assert "NaT" not in processed.text

    data = processed.json()
    assert data["feature_count"] == 1
    feature = data["features"][0]
    assert feature["properties"]["Name"] == "route-kml"
    for empty_field in ("timestamp", "begin", "end", "drawOrder"):
        assert empty_field not in feature["properties"]
    coords = feature["geometry"]["coordinates"]
    assert coords[0] == pytest.approx([-122.0, 37.0, 10.0], abs=1e-6)
    assert coords[1] == pytest.approx([-122.1, 37.1, 20.0], abs=1e-6)


def test_kmz_preview_and_process_3d(client: TestClient) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("doc.kml", _make_kml("route-kmz"))
    kmz_bytes = buf.getvalue()

    preview = client.post(
        "/file-upload/preview-file",
        files={"file": ("route.kmz", kmz_bytes, "application/vnd.google-earth.kmz")},
    )
    assert preview.status_code == 200
    assert preview.json()["feature_count"] == 1
    assert "Name" in preview.json()["available_properties"]

    processed = client.post(
        "/file-upload/process-file",
        files={"file": ("route.kmz", kmz_bytes, "application/vnd.google-earth.kmz")},
    )
    assert processed.status_code == 200
    assert "NaN" not in processed.text
    assert "NaT" not in processed.text

    data = processed.json()
    assert data["feature_count"] == 1
    feature = data["features"][0]
    assert feature["properties"]["Name"] == "route-kmz"
    for empty_field in ("timestamp", "begin", "end", "drawOrder"):
        assert empty_field not in feature["properties"]
    coords = feature["geometry"]["coordinates"]
    assert coords[0] == pytest.approx([-122.0, 37.0, 10.0], abs=1e-6)
    assert coords[1] == pytest.approx([-122.1, 37.1, 20.0], abs=1e-6)


def test_gpx_multilayer_fallback_selects_tracks(client: TestClient) -> None:
    gpx_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" creator="test">'
        "<trk><name>t1</name><trkseg>"
        '<trkpt lat="37.0" lon="-122.0"><ele>5</ele></trkpt>'
        '<trkpt lat="37.1" lon="-122.1"><ele>6</ele></trkpt>'
        "</trkseg></trk></gpx>"
    ).encode("utf-8")

    preview = client.post(
        "/file-upload/preview-file",
        files={"file": ("track.gpx", gpx_bytes, "application/gpx+xml")},
    )
    assert preview.status_code == 200
    assert preview.json()["feature_count"] == 1
    assert "name" in preview.json()["available_properties"]

    processed = client.post(
        "/file-upload/process-file",
        files={"file": ("track.gpx", gpx_bytes, "application/gpx+xml")},
    )
    assert processed.status_code == 200
    data = processed.json()
    assert data["feature_count"] == 1
    feature = data["features"][0]
    assert feature["properties"]["name"] == "t1"
    assert feature["geometry"]["type"] in ("LineString", "MultiLineString")
    coords = feature["geometry"]["coordinates"]
    first_coord = coords[0][0] if feature["geometry"]["type"] == "MultiLineString" else coords[0]
    assert first_coord[0] == pytest.approx(-122.0, abs=1e-6)
    assert first_coord[1] == pytest.approx(37.0, abs=1e-6)


@pytest.mark.parametrize("endpoint", ["/file-upload/preview-file", "/file-upload/process-file"])
def test_unrecognized_file_returns_400(client: TestClient, endpoint: str) -> None:
    resp = client.post(
        endpoint,
        files={"file": ("bad.txt", b"not a geospatial file", "text/plain")},
    )
    assert resp.status_code == 400


@pytest.mark.parametrize("endpoint", ["/file-upload/preview-file", "/file-upload/process-file"])
def test_invalid_zip_returns_400(client: TestClient, endpoint: str) -> None:
    resp = client.post(
        endpoint,
        files={"file": ("bad.zip", b"not a zip archive", "application/zip")},
    )
    assert resp.status_code == 400


@pytest.mark.parametrize("endpoint", ["/file-upload/preview-file", "/file-upload/process-file"])
def test_zip_without_shp_returns_400(client: TestClient, endpoint: str) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("readme.txt", "no shapefile here")
    resp = client.post(
        endpoint,
        files={"file": ("empty.zip", buf.getvalue(), "application/zip")},
    )
    assert resp.status_code == 400
    assert "No .shp file found" in resp.json()["detail"]


@pytest.mark.parametrize("endpoint", ["/file-upload/preview-file", "/file-upload/process-file"])
def test_zip_path_traversal_returns_400(client: TestClient, endpoint: str) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.txt", "traversal")
    resp = client.post(
        endpoint,
        files={"file": ("evil.zip", buf.getvalue(), "application/zip")},
    )
    assert resp.status_code == 400
    assert "Invalid ZIP file path" in resp.json()["detail"]


@pytest.mark.parametrize("endpoint", ["/file-upload/preview-file", "/file-upload/process-file"])
def test_max_features_exceeded_returns_400(client: TestClient, endpoint: str) -> None:
    features = [
        {
            "type": "Feature",
            "geometry": {
                "type": "LineString",
                "coordinates": [[-122.0, 37.0], [-122.1, 37.1]],
            },
            "properties": {"idx": idx},
        }
        for idx in range(file_upload.MAX_FEATURES + 1)
    ]
    raw_bytes = json.dumps({"type": "FeatureCollection", "features": features}).encode("utf-8")
    resp = client.post(
        endpoint,
        files={"file": ("many.geojson", raw_bytes, "application/geo+json")},
    )
    assert resp.status_code == 400
    assert f"Maximum allowed is {file_upload.MAX_FEATURES}" in resp.json()["detail"]
