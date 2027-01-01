# Copyright 2026 Google LLC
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


"""
File upload processing API endpoints
Processes geospatial files using GDAL library with auto-detection
Supports all GDAL-supported formats: GeoJSON, Shapefile, KML, KMZ, GPX, etc.
"""

import json
import logging
import tempfile
import os
import zipfile
import shutil
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, HTTPException, UploadFile, File, Form
from pydantic import BaseModel, Field
import asyncio

# Try to import pyogrio - make it optional so server can start without it
import numpy as np
import shapely
from pyproj import CRS, Transformer

try:
    import pyogrio
    from pyogrio.errors import DataLayerError, DataSourceError
    GDAL_AVAILABLE = True
except ImportError:
    GDAL_AVAILABLE = False
    pyogrio = None
    DataLayerError = Exception
    DataSourceError = Exception

# Setup logger
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("file_upload_api")

router = APIRouter(prefix="/file-upload", tags=["File Upload"])

# Maximum number of features allowed
MAX_FEATURES = 500

_UNRECOGNIZED_FORMAT_DETAIL = (
    "Failed to open file. Could not recognize the file format. "
    "Supported formats include: GeoJSON, Shapefile, KML, KMZ, GPX, and other GDAL-supported vector formats."
)


class FeatureInfo(BaseModel):
    """Information about a single feature"""
    geometry: Dict[str, Any] = Field(..., description="GeoJSON geometry object")
    properties: Dict[str, Any] = Field(default_factory=dict, description="Feature properties")


class FilePreviewResponse(BaseModel):
    """Response from file preview (analysis only)"""
    success: bool = Field(..., description="Whether preview was successful")
    feature_count: int = Field(..., description="Number of features found")
    available_properties: List[str] = Field(default_factory=list, description="Available property keys from features")
    message: Optional[str] = Field(None, description="Status message")


class FileProcessingResponse(BaseModel):
    """Response from file processing"""
    success: bool = Field(..., description="Whether processing was successful")
    feature_count: int = Field(..., description="Number of features found")
    features: List[FeatureInfo] = Field(..., description="List of processed features")
    available_properties: List[str] = Field(default_factory=list, description="Available property keys from features")
    message: Optional[str] = Field(None, description="Status message")


def extract_and_find_shapefile(zip_path: str) -> str:
    """
    Extract ZIP file safely and return the extraction root directory.

    Args:
        zip_path: Path to the ZIP file

    Returns:
        Path to the temporary root directory containing extracted files
    """
    extract_dir = tempfile.mkdtemp()
    real_extract_dir = os.path.realpath(extract_dir)

    try:
        with zipfile.ZipFile(zip_path, 'r') as zip_ref:
            for member in zip_ref.infolist():
                target_path = os.path.realpath(os.path.join(extract_dir, member.filename))
                if os.path.commonpath([real_extract_dir, target_path]) != real_extract_dir:
                    raise HTTPException(
                        status_code=400,
                        detail="Invalid ZIP file path"
                    )
            zip_ref.extractall(extract_dir)

        return extract_dir

    except HTTPException:
        if os.path.exists(extract_dir):
            shutil.rmtree(extract_dir, ignore_errors=True)
        raise
    except zipfile.BadZipFile:
        if os.path.exists(extract_dir):
            shutil.rmtree(extract_dir, ignore_errors=True)
        raise HTTPException(
            status_code=400,
            detail="Invalid ZIP file format"
        )
    except Exception as e:
        # Clean up on error
        if os.path.exists(extract_dir):
            shutil.rmtree(extract_dir, ignore_errors=True)
        raise HTTPException(
            status_code=400,
            detail=f"Failed to extract ZIP file: {str(e)}"
        )


def _resolve_target_path(file_path: str, is_directory: bool) -> str:
    """Resolve the geospatial file path, finding the first .shp file inside a directory."""
    if not is_directory:
        return file_path

    for root, dirs, files in os.walk(file_path):
        dirs[:] = sorted(d for d in dirs if d != "__MACOSX")
        for filename in sorted(files):
            if filename.lower().endswith(".shp"):
                return os.path.join(root, filename)

    raise HTTPException(
        status_code=400,
        detail="No .shp file found in the directory"
    )


def _select_layer_and_info(target_path: str) -> tuple[int, Dict[str, Any]]:
    """Open vector metadata with pyogrio and select the first non-empty layer (or layer 0)."""
    try:
        layers = pyogrio.list_layers(target_path)
    except (DataSourceError, DataLayerError):
        raise HTTPException(status_code=400, detail=_UNRECOGNIZED_FORMAT_DETAIL)

    if len(layers) == 0:
        raise HTTPException(status_code=400, detail="No layers found in file")

    try:
        # force_feature_count=True is required because KML/KMZ/GPX report -1 otherwise.
        info = pyogrio.read_info(target_path, layer=0, force_feature_count=True)
    except (DataSourceError, DataLayerError):
        raise HTTPException(status_code=400, detail=_UNRECOGNIZED_FORMAT_DETAIL)

    if int(info["features"]) == 0 and len(layers) > 1:
        for layer_idx in range(1, len(layers)):
            cand = pyogrio.read_info(target_path, layer=layer_idx, force_feature_count=True)
            if int(cand["features"]) > 0:
                return layer_idx, cand

    return 0, info


def _build_wgs84_transformer(raw_crs: Any) -> Optional[Transformer]:
    """Build a pyproj Transformer to WGS84 (EPSG:4326) when source CRS differs."""
    if not raw_crs:
        logger.warning("No spatial reference system found in layer - coordinates may need manual transformation")
        return None

    try:
        source_crs = CRS.from_user_input(raw_crs)
        target_crs = CRS.from_epsg(4326)
        logger.info(f"Source SRS detected: {source_crs.to_string()[:200]}...")
        # .equals() treats OGC:CRS84 as equivalent to EPSG:4326.
        if source_crs.equals(target_crs):
            logger.info("Source SRS is already WGS84, no transformation needed")
            return None

        transformer = Transformer.from_crs(source_crs, target_crs, always_xy=True)
        logger.info("Coordinate transformation created successfully")
        return transformer
    except Exception as e:
        logger.warning(f"Failed to create coordinate transformation: {str(e)}")
        return None


def _reproject_geometry(geom: shapely.Geometry, transformer: Transformer) -> shapely.Geometry:
    """Reproject a Shapely 2D or 3D geometry to WGS84 while preserving any Z coordinate."""
    def _transform_coords(coords: np.ndarray) -> np.ndarray:
        if len(coords) == 0:
            return coords
        xs, ys = transformer.transform(coords[:, 0], coords[:, 1])
        out = coords.copy()
        out[:, 0] = xs
        out[:, 1] = ys
        return out

    return shapely.transform(geom, _transform_coords, include_z=True)


def _normalize_field_value(
    value: Any,
    ogr_type: Optional[str] = None,
    ogr_subtype: Optional[str] = None,
) -> Any:
    """Convert pyogrio/NumPy values to JSON-safe native Python types."""
    if value is None:
        return None
    if isinstance(value, np.datetime64):
        return None if np.isnat(value) else str(value)
    if isinstance(value, (float, np.floating)):
        if np.isnan(value) or np.isinf(value):
            return None
        if ogr_subtype == "OFSTBoolean":
            return bool(int(value))
        if ogr_type in ("OFTInteger", "OFTInteger64"):
            return int(value)
        return float(value)
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, np.integer):
        if ogr_subtype == "OFSTBoolean":
            return bool(value)
        return int(value)
    if isinstance(value, np.ndarray):
        return [_normalize_field_value(v) for v in value.tolist()]
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return value


def _validate_geometry_coords(geometry_json: Dict[str, Any]) -> None:
    """Validate that all coordinates in a GeoJSON geometry fall within WGS84 bounds."""
    def _check_pair(lon: Any, lat: Any, is_point: bool = False) -> None:
        if not (-180 <= lon <= 180) or not (-90 <= lat <= 90):
            if is_point:
                logger.error(f"Invalid Point coordinates: lon={lon}, lat={lat}")
                detail = (
                    f"Invalid coordinates detected (lon={lon}, lat={lat}). "
                    "The file may be in a projected coordinate system that GDAL could not automatically transform. "
                    "Please ensure your shapefile includes a .prj file with projection information."
                )
            else:
                detail = (
                    f"Invalid coordinates detected (lon={lon}, lat={lat}). "
                    "The file appears to be in a projected coordinate system that GDAL could not automatically transform to WGS84. "
                    "Please ensure your shapefile includes a .prj file with projection information, or convert the file to WGS84 (EPSG:4326) before uploading."
                )
            raise HTTPException(status_code=400, detail=detail)

    def _validate_coords(coords_list: Any) -> None:
        for coord in coords_list:
            if isinstance(coord, (list, tuple)):
                if len(coord) >= 2 and isinstance(coord[0], (int, float)) and isinstance(coord[1], (int, float)):
                    _check_pair(coord[0], coord[1])
                elif coord and isinstance(coord[0], (list, tuple)):
                    _validate_coords(coord)

    geom_type = geometry_json.get("type")
    if geom_type == "Point":
        coords = geometry_json.get("coordinates", [])
        if len(coords) >= 2 and isinstance(coords[0], (int, float)) and isinstance(coords[1], (int, float)):
            _check_pair(coords[0], coords[1], is_point=True)
    elif geom_type in ["LineString", "MultiPoint", "Polygon", "MultiLineString", "MultiPolygon"]:
        _validate_coords(geometry_json.get("coordinates", []))
    elif geom_type == "GeometryCollection":
        for sub_geom in geometry_json.get("geometries", []):
            _validate_geometry_coords(sub_geom)


def process_file_with_gdal(file_path: str, is_directory: bool = False) -> Dict[str, Any]:
    """
    Process geospatial file using pyogrio (bundled GDAL/OGR) with auto-detection.

    Supports all GDAL-supported formats: GeoJSON, Shapefile, KML, KMZ, GPX, etc.

    Args:
        file_path: Path to the geospatial file or extracted shapefile directory
        is_directory: Whether file_path is a directory containing a .shp file

    Returns:
        Dictionary with features and metadata
    """
    if not GDAL_AVAILABLE:
        raise HTTPException(
            status_code=503,
            detail="Geospatial processing library (pyogrio) is not available."
        )

    try:
        target_path = _resolve_target_path(file_path, is_directory)
        selected_layer, info = _select_layer_and_info(target_path)

        feature_count = int(info["features"])
        if feature_count > MAX_FEATURES:
            raise HTTPException(
                status_code=400,
                detail=f"File contains {feature_count} features. Maximum allowed is {MAX_FEATURES} features."
            )

        if feature_count == 0:
            return {
                "features": [],
                "feature_count": 0,
                "available_properties": []
            }

        transformer = _build_wgs84_transformer(info.get("crs"))
        ogr_types = info.get("ogr_types") or []
        ogr_subtypes = info.get("ogr_subtypes") or []

        meta, _fids, geometries, field_data = pyogrio.raw.read(
            target_path,
            layer=selected_layer,
            max_features=MAX_FEATURES
        )

        field_names = meta.get("fields") if meta else []
        features = []
        property_keys = set()

        if geometries is not None:
            for row_idx, wkb in enumerate(geometries):
                if wkb is None:
                    continue

                geom = shapely.from_wkb(wkb)
                if transformer is not None:
                    geom = _reproject_geometry(geom, transformer)

                geometry_json = json.loads(shapely.to_geojson(geom))
                _validate_geometry_coords(geometry_json)

                properties = {}
                for col_idx, field_name in enumerate(field_names):
                    ogr_type = ogr_types[col_idx] if col_idx < len(ogr_types) else None
                    ogr_subtype = ogr_subtypes[col_idx] if col_idx < len(ogr_subtypes) else None
                    raw_value = field_data[col_idx][row_idx]
                    value = _normalize_field_value(raw_value, ogr_type=ogr_type, ogr_subtype=ogr_subtype)
                    if value is not None:
                        key = str(field_name)
                        properties[key] = value
                        property_keys.add(key)

                features.append(FeatureInfo(
                    geometry=geometry_json,
                    properties=properties
                ))

        return {
            "features": features,
            "feature_count": len(features),
            "available_properties": sorted(property_keys)
        }

    except HTTPException:
        raise
    except (DataSourceError, DataLayerError):
        raise HTTPException(status_code=400, detail=_UNRECOGNIZED_FORMAT_DETAIL)
    except Exception as e:
        logger.exception(f"Error processing file with pyogrio: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to process file with GDAL: {str(e)}"
        )


def preview_file_with_gdal(file_path: str, is_directory: bool = False) -> Dict[str, Any]:
    """
    Preview geospatial file using pyogrio (bundled GDAL/OGR) - only extracts metadata, not full features.

    Args:
        file_path: Path to the geospatial file or extracted shapefile directory
        is_directory: Whether file_path is a directory containing a .shp file

    Returns:
        Dictionary with feature count and available properties
    """
    if not GDAL_AVAILABLE:
        raise HTTPException(
            status_code=503,
            detail="Geospatial processing library (pyogrio) is not available."
        )

    try:
        target_path = _resolve_target_path(file_path, is_directory)
        _selected_layer, info = _select_layer_and_info(target_path)

        feature_count = int(info["features"])
        if feature_count > MAX_FEATURES:
            raise HTTPException(
                status_code=400,
                detail=f"File contains {feature_count} features. Maximum allowed is {MAX_FEATURES} features."
            )

        available_properties = sorted(str(f) for f in info["fields"]) if feature_count > 0 else []
        return {
            "feature_count": feature_count,
            "available_properties": available_properties
        }

    except HTTPException:
        raise
    except (DataSourceError, DataLayerError):
        raise HTTPException(status_code=400, detail=_UNRECOGNIZED_FORMAT_DETAIL)
    except Exception as e:
        logger.exception(f"Error previewing file with pyogrio: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to preview file with GDAL: {str(e)}"
        )


@router.post("/preview-file", response_model=FilePreviewResponse)
async def preview_geospatial_file(
    file: UploadFile = File(..., description="Geospatial file to preview (GeoJSON, Shapefile, KML, KMZ, GPX, etc.)")
):
    """
    Preview a geospatial file using GDAL - extracts metadata only (feature count, properties).
    
    This endpoint is used to get file information before processing, so the UI can show
    a naming dialog with available properties.
    
    Args:
        file: The geospatial file to preview
        
    Returns:
        FilePreviewResponse with feature count and available properties
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")
    
    temp_file_path = None
    extract_dir = None
    try:
        content = await file.read()
        file_extension = file.filename.split(".")[-1].lower() if "." in file.filename else ""
        
        # Check if it's a ZIP file (common for shapefiles)
        if file_extension == "zip":
            # Save ZIP file temporarily
            with tempfile.NamedTemporaryFile(mode="wb", suffix=".zip", delete=False) as temp_file:
                temp_file.write(content)
                temp_file_path = temp_file.name
            
            # Extract and find shapefile
            extract_dir = await asyncio.to_thread(extract_and_find_shapefile, temp_file_path)
            result = await asyncio.to_thread(preview_file_with_gdal, extract_dir, True)
        else:
            suffix = f".{file_extension}" if file_extension else ""
            with tempfile.NamedTemporaryFile(mode="wb", suffix=suffix, delete=False) as temp_file:
                temp_file.write(content)
                temp_file_path = temp_file.name
            
            result = await asyncio.to_thread(preview_file_with_gdal, temp_file_path, False)
        
        return FilePreviewResponse(
            success=True,
            feature_count=result["feature_count"],
            available_properties=result["available_properties"],
            message=f"File contains {result['feature_count']} features"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error previewing file: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to preview file: {str(e)}"
        )
    finally:
        # Clean up temporary files and directories
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.unlink(temp_file_path)
            except Exception as e:
                logger.warning(f"Failed to delete temporary file: {str(e)}")
        
        if extract_dir and os.path.exists(extract_dir):
            try:
                shutil.rmtree(extract_dir)
            except Exception as e:
                logger.warning(f"Failed to delete temporary directory: {str(e)}")


@router.post("/process-file", response_model=FileProcessingResponse)
async def process_geospatial_file(
    file: UploadFile = File(..., description="Geospatial file to process (GeoJSON, Shapefile, KML, KMZ, GPX, etc.)"),
    naming_type: Optional[str] = Form(None, description="Naming type: 'prefix', 'custom', or 'property'"),
    naming_value: Optional[str] = Form(None, description="Naming value (prefix, custom name, or property key)")
):
    """
    Process a geospatial file using GDAL library with auto-detection.
    
    Supports all GDAL-supported vector formats: GeoJSON, Shapefile, KML, KMZ, GPX, etc.
    GDAL automatically detects the file format and processes it accordingly.
    Enforces a maximum of 500 features.
    
    Args:
        file: The geospatial file to process (any GDAL-supported format)
        naming_type: Optional naming configuration type
        naming_value: Optional naming configuration value
        
    Returns:
        FileProcessingResponse with features and metadata
    """
    # Validate that a file was provided
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")
    
    # Create temporary file to save uploaded content
    temp_file_path = None
    extract_dir = None
    try:
        # Read file content as bytes (for binary formats like Shapefile, KMZ)
        content = await file.read()
        
        # Determine file extension for temporary file naming
        # GDAL uses extension hints for format detection
        file_extension = file.filename.split(".")[-1].lower() if "." in file.filename else ""
        
        # Check if it's a ZIP file (common for shapefiles)
        if file_extension == "zip":
            # Save ZIP file temporarily
            with tempfile.NamedTemporaryFile(mode="wb", suffix=".zip", delete=False) as temp_file:
                temp_file.write(content)
                temp_file_path = temp_file.name
            
            # Extract and find shapefile
            extract_dir = await asyncio.to_thread(extract_and_find_shapefile, temp_file_path)
            result = await asyncio.to_thread(process_file_with_gdal, extract_dir, True)
        else:
            # Create temporary file with appropriate extension for GDAL
            # Use binary mode to support all file types (not just text)
            suffix = f".{file_extension}" if file_extension else ""
            with tempfile.NamedTemporaryFile(mode="wb", suffix=suffix, delete=False) as temp_file:
                temp_file.write(content)
                temp_file_path = temp_file.name
            
            # Process file with GDAL in a thread pool to avoid blocking
            # GDAL will auto-detect the format
            result = await asyncio.to_thread(process_file_with_gdal, temp_file_path, False)
        
        return FileProcessingResponse(
            success=True,
            feature_count=result["feature_count"],
            features=result["features"],
            available_properties=result["available_properties"],
            message=f"Successfully processed {result['feature_count']} features"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error processing file: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to process file: {str(e)}"
        )
    finally:
        # Clean up temporary files and directories
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.unlink(temp_file_path)
            except Exception as e:
                logger.warning(f"Failed to delete temporary file: {str(e)}")
        
        if extract_dir and os.path.exists(extract_dir):
            try:
                shutil.rmtree(extract_dir)
            except Exception as e:
                logger.warning(f"Failed to delete temporary directory: {str(e)}")

