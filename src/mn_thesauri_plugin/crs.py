import logging
import os
import re
from pathlib import Path

import requests
from osgeo import osr

logger = logging.getLogger(__name__)

CUSTOM_EPSG_START = 100000
DATA_DIR = os.getenv("GEOSERVER_DATA_DIR", "/geoserver_data/data")
DATASTORE = os.getenv("DEFAULT_BACKEND_DATASTORE", "datastore")

def fix_getname():
    try:
        from osgeo import gdal
    except Exception as e:
        logger.debug("GDAL import skipped: %s", e)
        return

    ds_cls = getattr(gdal, "Dataset", None)
    if not ds_cls:
        return

    if hasattr(ds_cls, "GetName"):
        return

    def _getname(self):
        if hasattr(self, "GetDescription"):
            try:
                return self.GetDescription()
            except Exception:
                pass
        for attr in ("name", "filename"):
            if hasattr(self, attr):
                try:
                    return getattr(self, attr)
                except Exception:
                    pass
        return None

    try:
        setattr(ds_cls, "GetName", _getname)
    except Exception as e:
        logger.warning(e)


def ensure_prj_epsg(files):
    prj = _prj_path(files)
    if not prj:
        return {}

    text = Path(prj).read_text(encoding="utf-8", errors="ignore")
    info = resolve_any_crs(text)
    if info.get("official"):
        return {"code": info["code"], "proj4": None, "wkt": None, "source_srs": info.get("source_srs")}
    return {
        "code": info["code"],
        "proj4": info.get("proj4") or "",
        "wkt": info.get("wkt"),
        "source_srs": info.get("source_srs"),
    }


def _srs_to_source_string(srs, params=None):
    proj4 = _proj4(srs) or (params or {}).get("proj4") or ""
    if proj4:
        return proj4
    try:
        wkt = srs.ExportToWkt(["FORMAT=WKT1_GDAL"])
    except RuntimeError:
        try:
            wkt = srs.ExportToWkt()
        except RuntimeError:
            wkt = ""
    return (wkt or "").strip()


def resolve_any_crs(text_or_srs):
    if hasattr(text_or_srs, "ExportToWkt"):
        srs = text_or_srs
        params = {"kind": "generic"}
        text = ""
        try:
            text = srs.ExportToWkt() or ""
        except RuntimeError:
            text = ""
        lowered = text.lower()
        if text and any(
            token in lowered
            for token in (
                'projection["local"]',
                "orthographic",
                "van_der_grinten",
                "oblique_mercator",
                "hotine",
            )
        ):
            try:
                srs, params = _srs_from_prj(text)
            except ValueError:
                pass
    else:
        srs, params = _srs_from_prj(str(text_or_srs))

    official = _official_epsg(srs)
    source = _srs_to_source_string(srs, params)
    if official and official < CUSTOM_EPSG_START:
        return {
            "code": official,
            "source_srs": f"EPSG:{official}",
            "proj4": None,
            "wkt": None,
            "official": True,
        }
    if not source:
        raise ValueError("CRS has neither PROJ.4 nor usable WKT; cannot transform")
    code = _register(srs, params)
    wkt = _geotools_wkt(srs, params, code)
    try:
        _reload_geoserver()
    except requests.RequestException as e:
        logger.warning("GeoServer CRS reload failed: %s", e)
    return {
        "code": code,
        "source_srs": source,
        "proj4": _proj4(srs) or (params or {}).get("proj4") or "",
        "wkt": wkt,
        "official": False,
    }


def lookup_epsg(layer):
    srs = layer.GetSpatialRef() if layer else None
    if not srs:
        return None

    proj_code = srs.GetAuthorityCode("PROJCS")
    if proj_code and proj_code.isdigit():
        return f"EPSG:{proj_code}"

    if not srs.IsProjected():
        geo = srs.GetAuthorityCode("GEOGCS") or srs.GetAuthorityCode(None)
        if geo and geo.isdigit():
            return f"EPSG:{geo}"

    proj4 = _normalize_proj4(_proj4(srs))
    if not proj4:
        return None
    from django.db import connections

    with connections[DATASTORE].cursor() as cur:
        cur.execute(
            """
            SELECT srid, proj4text FROM spatial_ref_sys
            WHERE srid >= %s
            ORDER BY srid
            """,
            [CUSTOM_EPSG_START],
        )
        for srid, stored in cur.fetchall():
            if _normalize_proj4(stored or "") == proj4:
                return f"EPSG:{srid}"
    return None


def wkt_for_code(code):
    if not code:
        return None
    path = _properties_path()
    props = _load_properties(path)
    return props.get(int(code))


def _prj_path(files):
    prj = files.get("prj_file")
    if prj and Path(prj).exists():
        return Path(prj)
    base = files.get("base_file")
    if base:
        candidate = Path(base).with_suffix(".prj")
        if candidate.exists():
            return candidate
    return None


def _param(text, *names):
    for name in names:
        m = re.search(
            rf'PARAMETER\["{re.escape(name)}"\s*,\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)',
            text,
            re.I,
        )
        if m:
            return float(m.group(1))
    return None


def _srs_from_prj(text):
    lowered = text.lower()
    if "van_der_grinten" in lowered or "vandergrinten" in lowered:
        params = {"kind": "vandg"}
        return _from_proj4("+proj=vandg +lon_0=0 +x_0=0 +y_0=0 +datum=WGS84 +units=m +no_defs"), params

    if 'projection["local"]' in lowered or "orthographic" in lowered:
        lat = _param(text, "Latitude_Of_Center", "Latitude of projection centre", "latitude_of_center")
        lon = _param(text, "Longitude_Of_Center", "Longitude of projection centre", "longitude_of_center")
        az = _param(text, "Azimuth", "Azimuth at projection centre") or 0.0
        k = _param(text, "Scale_Factor", "Scale factor at projection centre") or 1.0
        x0 = _param(text, "False_Easting", "Easting at projection centre") or 0.0
        y0 = _param(text, "False_Northing", "Northing at projection centre") or 0.0
        if lat is None or lon is None:
            raise ValueError("Local/Orthographic .prj missing center lat/lon")
        if abs(az) > 1e-6:
            proj4 = (
                f"+proj=omerc +lat_0={lat} +lonc={lon} +alpha={az} +gamma={az} "
                f"+k={k} +x_0={x0} +y_0={y0} +ellps=GRS80 +units=m +no_defs"
            )
            params = {
                "kind": "omerc",
                "lat": lat,
                "lon": lon,
                "az": az,
                "gamma": az,
                "k": k,
                "x0": x0,
                "y0": y0,
                "proj4": proj4,
            }
        else:
            proj4 = (
                f"+proj=ortho +lat_0={lat} +lon_0={lon} +x_0={x0} +y_0={y0} "
                f"+ellps=GRS80 +units=m +no_defs"
            )
            params = {
                "kind": "ortho",
                "lat": lat,
                "lon": lon,
                "k": k,
                "x0": x0,
                "y0": y0,
                "proj4": proj4,
            }
        return _from_proj4(proj4), params

    if any(
        token in lowered
        for token in (
            "rectified_skew_orthomorphic",
            "hotine oblique mercator",
            "hotine_oblique_mercator",
            "oblique_mercator",
        )
    ):
        lat = _param(text, "Latitude_Of_Center", "Latitude of projection centre", "latitude_of_center")
        lon = _param(text, "Longitude_Of_Center", "Longitude of projection centre", "longitude_of_center")
        az = _param(text, "Azimuth", "Azimuth at projection centre") or 0
        gamma = _param(
            text, "XY_Plane_Rotation", "Angle from Rectified to Skew Grid", "rectified_grid_angle"
        ) or 0
        k = _param(text, "Scale_Factor", "Scale factor at projection centre") or 1
        x0 = _param(text, "False_Easting", "Easting at projection centre") or 0
        y0 = _param(text, "False_Northing", "Northing at projection centre") or 0
        if lat is not None and lon is not None:
            proj4 = (
                f"+proj=omerc +lat_0={lat} +lonc={lon} +alpha={az} +gamma={gamma} "
                f"+k={k} +x_0={x0} +y_0={y0} +ellps=WGS84 +units=m +no_defs"
            )
            params = {
                "kind": "omerc",
                "lat": lat,
                "lon": lon,
                "az": az,
                "gamma": gamma,
                "k": k,
                "x0": x0,
                "y0": y0,
                "proj4": proj4,
            }
            return _from_proj4(proj4), params

    srs = osr.SpatialReference()
    if srs.SetFromUserInput(text) == 0:
        return srs, {"kind": "generic", "proj4": _proj4(srs)}
    srs = osr.SpatialReference()
    if srs.ImportFromESRI(text.splitlines()) == 0:
        srs.MorphFromESRI()
        return srs, {"kind": "generic", "proj4": _proj4(srs)}
    raise ValueError("Unreadable .prj")


def _from_proj4(proj4):
    srs = osr.SpatialReference()
    if srs.ImportFromProj4(proj4) != 0:
        raise ValueError(f"PROJ.4 rejected: {proj4}")
    return srs


def _official_epsg(srs):
    try:
        srs.AutoIdentifyEPSG()
    except RuntimeError as e:
        logger.debug("AutoIdentifyEPSG failed: %s", e)
    if srs.IsProjected():
        name = (srs.GetAuthorityName("PROJCS") or "").upper()
        code = srs.GetAuthorityCode("PROJCS")
        if name == "EPSG" and code and code.isdigit() and int(code) < CUSTOM_EPSG_START:
            return int(code)
        return None
    name = (srs.GetAuthorityName("GEOGCS") or srs.GetAuthorityName(None) or "").upper()
    code = srs.GetAuthorityCode("GEOGCS") or srs.GetAuthorityCode(None)
    if name == "EPSG" and code and code.isdigit() and int(code) < CUSTOM_EPSG_START:
        return int(code)
    return None


def _proj4(srs):
    try:
        return (srs.ExportToProj4() or "").strip()
    except RuntimeError:
        return ""


def _normalize_proj4(proj4):
    parts = []
    for token in (proj4 or "").split():
        if token.startswith("+"):
            parts.append(token)
    return " ".join(sorted(parts))


def _geotools_wkt(srs, params, code=None):
    kind = (params or {}).get("kind")
    if kind == "omerc":
        wkt = (
            f'PROJCS["Local_Oblique_Mercator",'
            f'GEOGCS["WGS 84",'
            f'DATUM["WGS_1984",'
            f'SPHEROID["WGS 84",6378137.0,298.257223563]],'
            f'PRIMEM["Greenwich",0.0],'
            f'UNIT["degree",0.017453292519943295]],'
            f'PROJECTION["Hotine_Oblique_Mercator_Azimuth_Center"],'
            f'PARAMETER["latitude_of_center",{params["lat"]}],'
            f'PARAMETER["longitude_of_center",{params["lon"]}],'
            f'PARAMETER["azimuth",{params["az"]}],'
            f'PARAMETER["rectified_grid_angle",{params["gamma"]}],'
            f'PARAMETER["scale_factor",{params["k"]}],'
            f'PARAMETER["false_easting",{params["x0"]}],'
            f'PARAMETER["false_northing",{params["y0"]}],'
            f'UNIT["metre",1.0],'
            f'AXIS["Easting",EAST],'
            f'AXIS["Northing",NORTH]'
        )
        if code:
            wkt += f',AUTHORITY["EPSG","{code}"]'
        return wkt + "]"
    if kind == "vandg":
        wkt = (
            'PROJCS["World_VanDerGrinten_I",'
            'GEOGCS["WGS 84",'
            'DATUM["WGS_1984",'
            'SPHEROID["WGS 84",6378137.0,298.257223563]],'
            'PRIMEM["Greenwich",0.0],'
            'UNIT["degree",0.017453292519943295]],'
            'PROJECTION["VanDerGrinten"],'
            'PARAMETER["central_meridian",0.0],'
            'PARAMETER["false_easting",0.0],'
            'PARAMETER["false_northing",0.0],'
            'UNIT["metre",1.0]'
        )
        if code:
            wkt += f',AUTHORITY["EPSG","{code}"]'
        return wkt + "]"
    if kind == "ortho":
        wkt = (
            f'PROJCS["Local_Orthographic",'
            f'GEOGCS["GCS_ITRF_2008",'
            f'DATUM["D_ITRF_2008",'
            f'SPHEROID["GRS_1980",6378137.0,298.257222101]],'
            f'PRIMEM["Greenwich",0.0],'
            f'UNIT["degree",0.017453292519943295]],'
            f'PROJECTION["Orthographic"],'
            f'PARAMETER["latitude_of_origin",{params["lat"]}],'
            f'PARAMETER["central_meridian",{params["lon"]}],'
            f'PARAMETER["false_easting",{params["x0"]}],'
            f'PARAMETER["false_northing",{params["y0"]}],'
            f'UNIT["metre",1.0],'
            f'AXIS["Easting",EAST],'
            f'AXIS["Northing",NORTH]'
        )
        if code:
            wkt += f',AUTHORITY["EPSG","{code}"]'
        return wkt + "]"
    return _wkt1_gdal(srs, code)


def _wkt1_gdal(srs, code=None):
    try:
        wkt = srs.ExportToWkt(["FORMAT=WKT1_GDAL"])
    except RuntimeError:
        wkt = srs.ExportToWkt()
    wkt = " ".join(wkt.split())
    wkt = wkt.replace(
        'PROJECTION["Hotine_Oblique_Mercator"]',
        'PROJECTION["Hotine_Oblique_Mercator_Azimuth_Center"]',
    )
    wkt = wkt.replace('PROJECTION["Van_der_Grinten_I"]', 'PROJECTION["VanDerGrinten"]')
    wkt = wkt.replace('PROJECTION["Van_der_Grinten_l"]', 'PROJECTION["VanDerGrinten"]')
    if code and f'AUTHORITY["EPSG","{code}"]' not in wkt and wkt.endswith("]"):
        wkt = wkt[:-1] + f',AUTHORITY["EPSG","{code}"]]'
    return wkt


def _properties_path():
    path = Path(DATA_DIR) / "user_projections" / "epsg.properties"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _load_properties(path):
    if not path.exists():
        return {}
    kept = {}
    dirty = False
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#") or "=" not in raw:
            continue
        key, val = raw.split("=", 1)
        if not key.strip().isdigit():
            continue
        if "van_der_grinten" in val.lower():
            dirty = True
            continue
        kept[int(key)] = val.strip()
    if dirty:
        path.write_text("".join(f"{c}={w}\n" for c, w in sorted(kept.items())), encoding="utf-8")
    return kept


def _register(srs, params):
    path = _properties_path()
    proj4 = _normalize_proj4(_proj4(srs))
    existing = _load_properties(path)

    if proj4:
        for code, wkt in existing.items():
            other = osr.SpatialReference()
            try:
                if other.SetFromUserInput(wkt) != 0:
                    continue
                if _normalize_proj4(_proj4(other)) == proj4:
                    _ensure_postgis(code, srs, params)
                    return code
            except RuntimeError:
                continue

    code = max([c for c in existing if c >= CUSTOM_EPSG_START], default=CUSTOM_EPSG_START - 1) + 1
    existing[code] = _geotools_wkt(srs, params, code)
    path.write_text("".join(f"{c}={w}\n" for c, w in sorted(existing.items())), encoding="utf-8")
    _ensure_postgis(code, srs, params)
    logger.info("Registered local CRS as EPSG:%s", code)
    return code


def _ensure_postgis(code, srs, params):
    from django.db import connections

    with connections[DATASTORE].cursor() as cur:
        cur.execute(
            """
            INSERT INTO spatial_ref_sys (srid, auth_name, auth_srid, srtext, proj4text)
            VALUES (%s, 'EPSG', %s, %s, %s)
            ON CONFLICT (srid) DO UPDATE
            SET srtext = EXCLUDED.srtext, proj4text = EXCLUDED.proj4text
            """,
            [code, code, _geotools_wkt(srs, params, code), _proj4(srs)],
        )


def _reload_geoserver():
    from django.conf import settings
    from geonode.utils import OGC_Servers_Handler

    ogc = OGC_Servers_Handler(settings.OGC_SERVER)["default"]
    user, password = ogc.credentials
    rest = ogc.rest.rstrip("/")
    for endpoint in ("/reload", "/reset"):
        resp = requests.post(rest + endpoint, auth=(user, password), timeout=120)
        resp.raise_for_status()


_patched = False


def fix_shapefile_handler():
    global _patched
    if _patched:
        return

    import shlex

    from django.db.utils import OperationalError, ProgrammingError
    from geonode.upload.handlers.shapefile.handler import ShapeFileHandler

    orig_pre = ShapeFileHandler.pre_validation
    orig_ogr = ShapeFileHandler.create_ogr2ogr_command
    orig_extract = ShapeFileHandler.extract_resource_to_publish
    orig_create = getattr(ShapeFileHandler, "create_geonode_resource", None)
    _crs_errors = (ValueError, OSError, RuntimeError, OperationalError, ProgrammingError)

    def pre_validation(self, files, execution_id, **kwargs):
        try:
            ensure_prj_epsg(files)
        except _crs_errors as e:
            logger.warning("CRS normalize skipped: %s", e)
        return orig_pre(self, files, execution_id, **kwargs)

    def create_ogr2ogr_command(files, original_name, ovverwrite_layer, alternate, **kwargs):
        info = {}
        try:
            info = ensure_prj_epsg(files) or {}
        except _crs_errors as e:
            logger.warning("CRS normalize skipped before ogr2ogr: %s", e)
        cmd = orig_ogr(files, original_name, ovverwrite_layer, alternate, **kwargs)
        proj4 = info.get("proj4")
        source_srs = info.get("source_srs") or proj4
        code = info.get("code")
        input_file = files.get("temp_vrt_file") or files.get("base_file")
        quoted_input = shlex.quote(input_file) if input_file else None

        srs_opts = None
        if source_srs and not (code and code < CUSTOM_EPSG_START and str(source_srs).upper().startswith("EPSG:")):
            srs_opts = f"-s_srs {shlex.quote(source_srs)} -t_srs EPSG:4326"
        elif proj4:
            srs_opts = f"-s_srs {shlex.quote(proj4)} -t_srs EPSG:4326"
        elif code and code < CUSTOM_EPSG_START:
            srs_opts = f"-a_srs EPSG:{code}"

        if srs_opts:
            if quoted_input and f" {quoted_input} " in cmd:
                cmd = cmd.replace(f" {quoted_input} ", f" {srs_opts} {quoted_input} ", 1)
            else:
                marker = " -f "
                if marker in cmd:
                    head, tail = cmd.split(marker, 1)
                    cmd = f"{head} {srs_opts}{marker}{tail}"
                else:
                    cmd = f"{srs_opts} {cmd}"
            logger.info("ogr2ogr CRS opts for %s: %s", original_name, srs_opts)
        elif code and code >= CUSTOM_EPSG_START:
            logger.error(
                "Custom CRS EPSG:%s for %s has no PROJ.4; geometries will NOT be transformed",
                code,
                original_name,
            )
        return cmd

    def identify_authority(self, layer):
        found = lookup_epsg(layer)
        if not found:
            return None
        try:
            if int(str(found).split(":")[-1]) >= CUSTOM_EPSG_START:
                return "EPSG:4326"
        except ValueError:
            pass
        return found

    def extract_resource_to_publish(self, files, action, layer_name, alternate, **kwargs):
        resources = orig_extract(self, files, action, layer_name, alternate, **kwargs)
        try:
            info = ensure_prj_epsg(files) or {}
        except _crs_errors as e:
            logger.warning("CRS lookup during publish skipped: %s", e)
            info = {}
        code = info.get("code")
        if not code:
            return resources
        crs = "EPSG:4326" if (info.get("proj4") or code >= CUSTOM_EPSG_START) else f"EPSG:{code}"
        for resource in resources:
            resource["crs"] = crs
        return resources

    def publish_resources(resources, catalog, store, workspace):
        for resource in resources:
            crs = resource.get("crs") or "EPSG:4326"
            name = resource.get("name")
            try:
                catalog.publish_featuretype(
                    name=name,
                    store=store,
                    native_crs=crs,
                    srs=crs,
                    jdbc_virtual_table=name,
                )
            except Exception as e:
                if name and f"Resource named {name} already exists in store:" in str(e):
                    logger.warning("layer already published: %s", name)
                    continue
                logger.exception("GeoServer publish failed for %s", name)
                raise
        return True

    def create_geonode_resource(self, *args, **kwargs):
        dataset = orig_create(self, *args, **kwargs)
        try:
            from .signals import set_data_format_metadata

            set_data_format_metadata(dataset, "shp")
        except Exception as e:
            logger.warning(e)
        return dataset

    ShapeFileHandler.pre_validation = pre_validation
    ShapeFileHandler.create_ogr2ogr_command = staticmethod(create_ogr2ogr_command)
    ShapeFileHandler.identify_authority = identify_authority
    ShapeFileHandler.extract_resource_to_publish = extract_resource_to_publish
    ShapeFileHandler.publish_resources = staticmethod(publish_resources)
    if orig_create is not None:
        ShapeFileHandler.create_geonode_resource = create_geonode_resource

    try:
        from geonode.layers import utils as layer_utils
    except ImportError:
        layer_utils = None
    if layer_utils is not None and hasattr(layer_utils, "download_from_wfs"):
        from urllib.parse import urlencode

        from django.conf import settings
        from geonode.base.auth import get_or_create_token
        from geonode.utils import HttpClient

        def download_from_wfs(resource, download_format, user):
            fmt_map = {"application/zip": "shape-zip", "text/csv": "csv"}
            params = {
                "service": "WFS",
                "version": "1.1.0",
                "request": "GetFeature",
                "typeName": resource.alternate,
                "outputFormat": fmt_map.get(download_format, download_format),
                "srsName": "EPSG:4326",
            }
            if not user.is_anonymous:
                params["access_token"] = get_or_create_token(user)
            url = f"{settings.OGC_SERVER['default']['LOCATION']}ows?{urlencode(params)}"
            return HttpClient().request(url=url, method="get")

        layer_utils.download_from_wfs = download_from_wfs

    _patched = True

_raster_patched = False


def _fix_tfw_decimal_commas(base_path):
    candidates = [
        Path(base_path).with_suffix(".tfw"),
        Path(str(base_path) + ".tfw"),
    ]
    tfw = next((p for p in candidates if p.exists()), None)
    if not tfw:
        return
    text = tfw.read_text(encoding="utf-8", errors="ignore")
    if "," not in text:
        return
    fixed = "\n".join(line.strip().replace(",", ".") for line in text.splitlines() if line.strip())
    if fixed:
        tfw.write_text(fixed + "\n", encoding="utf-8")


def _raster_source_proj4(ds, files):
    if ds and ds.GetSpatialRef():
        try:
            info = resolve_any_crs(ds.GetSpatialRef())
            return info.get("source_srs") or info.get("proj4")
        except (ValueError, RuntimeError) as e:
            logger.warning(e)

    prj = _prj_path(files)
    if not prj and files.get("base_file"):
        candidate = Path(files["base_file"]).with_suffix(".prj")
        prj = candidate if candidate.exists() else None
    if prj and Path(prj).exists():
        try:
            info = resolve_any_crs(Path(prj).read_text(encoding="utf-8", errors="ignore"))
            return info.get("source_srs") or info.get("proj4")
        except (ValueError, RuntimeError) as e:
            logger.warning(e)
    return None


_RPC_SIDECAR_EXTS = (".rpb", ".rpc", ".imd", ".til")
_DG_NAME_MARKERS = ("-M2AS-", "-P2AS-", "-M1BS-", "-P1BS-", "-M2BS-", "-P2BS-", "WV01", "WV02", "WV03", "GE01")


def _sidecar_paths_beside_base(base):
    base_path = Path(base)
    parent = base_path.parent
    stem = base_path.stem
    found = {}
    if not parent.is_dir():
        return found
    try:
        entries = list(parent.iterdir())
    except OSError:
        return found
    stem_u = stem.upper()
    for p in entries:
        if not p.is_file():
            continue
        if p.stem.upper() != stem_u:
            continue
        ext = p.suffix.lower()
        if ext in _RPC_SIDECAR_EXTS:
            found.setdefault(ext, p)
    return found


def _attach_rpc_sidecars(files, base):
    import shutil

    base_path = Path(base)
    attached = []
    sources = {}

    for key, val in list((files or {}).items()):
        if not val or not isinstance(val, (str, Path)):
            continue
        p = Path(val)
        if not p.exists():
            continue
        ext = p.suffix.lower()
        key_l = str(key).lower()
        if ext not in _RPC_SIDECAR_EXTS:
            matched = next((e for e in _RPC_SIDECAR_EXTS if key_l.startswith(e.lstrip("."))), None)
            if not matched:
                continue
            ext = matched
        sources[ext] = p

    for ext, p in _sidecar_paths_beside_base(base).items():
        sources.setdefault(ext, p)

    for ext, p in sources.items():
        targets = {base_path.with_suffix(ext.lower()), base_path.with_suffix(ext.upper())}
        for target in targets:
            try:
                if p.resolve() != target.resolve():
                    shutil.copy2(p, target)
                attached.append(str(target))
            except OSError as e:
                logger.debug("Could not attach sidecar %s -> %s: %s", p, target, e)
    return attached


def _has_rpc(ds, base_path):
    try:
        rpc = ds.GetMetadata("RPC") if ds else None
        if rpc:
            return True
    except RuntimeError:
        pass
    p = Path(base_path)
    for ext in (".RPB", ".rpb", ".RPC", ".rpc"):
        if p.with_suffix(ext).exists():
            return True
    for ext, path in _sidecar_paths_beside_base(base_path).items():
        if ext in (".rpb", ".rpc") and path.exists():
            return True
    return False


def _looks_like_rpc_product(base):
    name = Path(base).name.upper()
    return any(marker in name for marker in _DG_NAME_MARKERS)


def _rpc_height_hint(base, ds=None, files=None):
    candidates = []

    def _scan_text(text):
        if not text:
            return None
        for pattern in (
            r"heightOffset\s*=\s*([+-]?\d+(?:\.\d+)?)",
            r"HEIGHT_OFF\s*=\s*([+-]?\d+(?:\.\d+)?)",
            r"(?:mean|avg)_?HAE\s*=\s*([+-]?\d+(?:\.\d+)?)",
            r"HAE\s*=\s*([+-]?\d+(?:\.\d+)?)",
        ):
            m = re.search(pattern, text, re.IGNORECASE)
            if m:
                try:
                    return float(m.group(1))
                except ValueError:
                    continue
        return None

    try:
        rpc = ds.GetMetadata("RPC") if ds else None
        if rpc:
            for key in ("HEIGHT_OFF", "heightOffset", "HEIGHT_OFFSET"):
                if key in rpc and str(rpc[key]).strip():
                    candidates.append(float(rpc[key]))
                    break
    except (RuntimeError, TypeError, ValueError):
        pass

    paths = []
    p = Path(base)
    for ext in (".RPB", ".rpb", ".RPC", ".rpc", ".IMD", ".imd"):
        cand = p.with_suffix(ext)
        if cand.exists():
            paths.append(cand)
    for val in (files or {}).values():
        if not val:
            continue
        cand = Path(val)
        if cand.exists() and cand.suffix.lower() in (".rpb", ".rpc", ".imd"):
            paths.append(cand)

    for path in paths:
        try:
            found = _scan_text(path.read_text(encoding="utf-8", errors="ignore"))
            if found is not None:
                candidates.append(found)
        except OSError:
            continue

    if not candidates:
        return 0.0
    height = candidates[0]
    logger.info("RPC height hint for %s: %s m", base, height)
    return height


def _validate_warped_geotiff(path):
    from osgeo import gdal

    ds = gdal.Open(path)
    if ds is None:
        raise ValueError(f"Warped GeoTIFF is unreadable: {path}")
    if ds.RasterXSize < 2 or ds.RasterYSize < 2:
        ds = None
        raise ValueError(f"Warped GeoTIFF has invalid size: {path}")
    gt = ds.GetGeoTransform()
    if not gt or abs(gt[1]) < 1e-12 or abs(gt[5]) < 1e-12:
        ds = None
        raise ValueError(f"Warped GeoTIFF missing geotransform: {path}")
    pixel = max(abs(gt[1]), abs(gt[5]))
    if pixel > 1.0:
        ds = None
        raise ValueError(f"Warped GeoTIFF still looks unprojected (pixel={pixel}): {path}")
    try:
        srs = ds.GetSpatialRef()
        epsg = _official_epsg(srs) if srs else None
        if epsg and epsg != 4326:
            logger.warning("Warped file SRS is EPSG:%s (expected 4326)", epsg)
    except Exception:
        pass
    ds = None


def _strip_rpc_metadata(ds):
    try:
        rpc = ds.GetMetadata("RPC") or {}
        for key in list(rpc.keys()):
            try:
                ds.SetMetadataItem(key, None, "RPC")
            except RuntimeError:
                pass
        ds.SetMetadata({}, "RPC")
    except RuntimeError:
        pass
    try:
        for key in list((ds.GetMetadata_Dict() or {}).keys()):
            if "RPC" in key.upper() or key.upper().startswith("RPB"):
                try:
                    ds.SetMetadataItem(key, None)
                except RuntimeError:
                    pass
    except RuntimeError:
        pass


def _rewrite_geotiff_without_rpc(src_path, dst_path):
    from osgeo import gdal

    src = gdal.Open(src_path)
    if src is None:
        raise ValueError(f"Cannot open {src_path} to strip RPC")

    driver = gdal.GetDriverByName("GTiff")
    band1 = src.GetRasterBand(1)
    dtype = band1.DataType
    opts = ["TILED=YES", "COMPRESS=LZW", "BIGTIFF=IF_SAFER"]
    dst = driver.Create(dst_path, src.RasterXSize, src.RasterYSize, src.RasterCount, dtype, options=opts)
    if dst is None:
        src = None
        raise ValueError(f"Cannot create RPC-free GeoTIFF: {dst_path}")

    gt = src.GetGeoTransform()
    if gt:
        dst.SetGeoTransform(gt)
    srs = src.GetSpatialRef()
    if srs:
        dst.SetSpatialRef(srs)
    elif src.GetProjection():
        dst.SetProjection(src.GetProjection())
    else:
        from osgeo import osr

        srs4326 = osr.SpatialReference()
        srs4326.ImportFromEPSG(4326)
        try:
            srs4326.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        except AttributeError:
            pass
        dst.SetSpatialRef(srs4326)

    bx, by = band1.GetBlockSize()
    bx = max(int(bx or 512), 1)
    by = max(int(by or 512), 1)
    xsize, ysize = src.RasterXSize, src.RasterYSize

    for i in range(1, src.RasterCount + 1):
        sb = src.GetRasterBand(i)
        db = dst.GetRasterBand(i)
        for y in range(0, ysize, by):
            h = min(by, ysize - y)
            for x in range(0, xsize, bx):
                w = min(bx, xsize - x)
                data = sb.ReadRaster(x, y, w, h)
                if data is not None:
                    db.WriteRaster(x, y, w, h, data)
        nd = sb.GetNoDataValue()
        if nd is not None:
            try:
                db.SetNoDataValue(nd)
            except RuntimeError:
                pass
        try:
            db.SetColorInterpretation(sb.GetColorInterpretation())
        except RuntimeError:
            pass
        db.FlushCache()

    dst.FlushCache()
    dst = None
    src = None

    check = gdal.Open(dst_path, gdal.GA_Update)
    if check is not None:
        try:
            if check.GetMetadata("RPC"):
                _strip_rpc_metadata(check)
                check.FlushCache()
        finally:
            check = None


def _finalize_warped_geotiff(path):
    import shutil
    import tempfile

    from osgeo import gdal

    path = str(path)
    ds = gdal.Open(path, gdal.GA_Update)
    if ds:
        try:
            _strip_rpc_metadata(ds)
            try:
                ds.FlushCache()
            except RuntimeError:
                pass
            try:
                ds.BuildOverviews("AVERAGE", [2, 4, 8, 16, 32])
            except RuntimeError:
                pass
        finally:
            ds = None

    tmp_dir = tempfile.mkdtemp(prefix="gn_norpc_")
    clean = str(Path(tmp_dir) / "clean_4326.tif")
    try:
        wrote = False
        try:
            out = gdal.Translate(
                clean,
                path,
                format="GTiff",
                creationOptions=["TILED=YES", "COMPRESS=LZW", "BIGTIFF=IF_SAFER"],
                options=["-norpc"],
            )
            if out is not None:
                out = None
                wrote = True
        except Exception as e:
            if "norpc" not in str(e).lower() and "unknown option" not in str(e).lower():
                logger.warning("gdal.Translate -norpc error: %s", e)

        if not wrote:
            logger.info("Rewriting %s without RPC (GDAL has no -norpc)", path)
            _rewrite_geotiff_without_rpc(path, clean)

        if not Path(clean).exists():
            logger.warning("RPC-free rewrite failed for %s; leaving file as-is", path)
            return

        bak = path + ".withrpc.bak"
        try:
            if Path(bak).exists():
                Path(bak).unlink()
            Path(path).replace(bak)
            shutil.move(clean, path)
            try:
                Path(bak).unlink()
            except OSError:
                pass
        except OSError:
            shutil.copy2(clean, path)

        for side in (
            Path(path).with_suffix(".RPB"),
            Path(path).with_suffix(".rpb"),
            Path(path).with_suffix(".RPC"),
            Path(path).with_suffix(".rpc"),
            Path(str(path) + ".aux.xml"),
        ):
            try:
                if side.exists():
                    side.unlink()
            except OSError:
                pass
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _drop_sidecar_keys(files):
    files = dict(files)
    for key in list(files.keys()):
        kl = str(key).lower()
        if kl.startswith(("rpb_", "rpc_", "imd_", "til_")) or kl in (
            "rpb_file",
            "rpc_file",
            "imd_file",
            "til_file",
        ):
            files.pop(key, None)
    return files


def _warp_raster_to_4326(base, src_proj=None, use_rpc=False, rpc_height=None):
    import shutil
    import subprocess
    import tempfile

    from osgeo import gdal

    tmp_dir = tempfile.mkdtemp(prefix="gn_warp_")
    tmp_out = str(Path(tmp_dir) / "warped_4326.tif")
    creation = ["TILED=YES", "COMPRESS=LZW", "BIGTIFF=IF_SAFER"]

    def _replace_base():
        bak = base + ".pre4326.bak"
        try:
            if Path(bak).exists():
                Path(bak).unlink()
            Path(base).replace(bak)
            shutil.move(tmp_out, base)
        except OSError:
            shutil.copy2(tmp_out, base)
        finally:
            for side in (
                Path(base).with_suffix(".tfw"),
                Path(str(base) + ".aux.xml"),
                Path(base).with_suffix(".RPB"),
                Path(base).with_suffix(".rpb"),
                Path(base).with_suffix(".RPC"),
                Path(base).with_suffix(".rpc"),
            ):
                try:
                    if side.exists():
                        side.unlink()
                except OSError:
                    pass
            try:
                if Path(bak).exists():
                    Path(bak).unlink()
            except OSError:
                pass

    if use_rpc:
        if rpc_height is None:
            rpc_height = 0.0
        height_opt = f"RPC_HEIGHT={rpc_height}"
        cmd = [
            "gdalwarp",
            "-overwrite",
            "-rpc",
            "-to",
            height_opt,
            "-t_srs",
            "EPSG:4326",
            "-r",
            "bilinear",
            "-dstalpha",
            "-multi",
            "-wo",
            "NUM_THREADS=ALL_CPUS",
            "-co",
            "TILED=YES",
            "-co",
            "COMPRESS=LZW",
            "-co",
            "BIGTIFF=IF_SAFER",
            base,
            tmp_out,
        ]
        logger.info("RPC gdalwarp: %s", " ".join(cmd))
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
        except (OSError, subprocess.TimeoutExpired) as e:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise ValueError(f"gdalwarp RPC failed to start: {e}") from e
        if proc.returncode != 0 or not Path(tmp_out).exists():
            err = (proc.stderr or proc.stdout or "").strip()
            logger.warning("gdalwarp CLI failed (%s); trying gdal.Warp rpc=True", err[:500])
            warped = gdal.Warp(
                tmp_out,
                base,
                dstSRS="EPSG:4326",
                format="GTiff",
                creationOptions=creation,
                rpc=True,
                resampleAlg=gdal.GRA_Bilinear,
                dstAlpha=True,
                transformerOptions=[height_opt],
                multithread=True,
                warpOptions=["NUM_THREADS=ALL_CPUS"],
            )
            if warped is None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise ValueError(f"RPC warp failed for {base}: {err}")
            warped = None
        try:
            _validate_warped_geotiff(tmp_out)
            _finalize_warped_geotiff(tmp_out)
        except ValueError:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        _replace_base()
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return

    warp_kwargs = {
        "dstSRS": "EPSG:4326",
        "format": "GTiff",
        "creationOptions": creation,
        "multithread": True,
        "resampleAlg": gdal.GRA_Bilinear,
        "dstAlpha": True,
        "warpOptions": ["NUM_THREADS=ALL_CPUS"],
    }
    if src_proj:
        warp_kwargs["srcSRS"] = src_proj

    logger.info("Warping GeoTIFF %s -> EPSG:4326 (src=%s)", base, (src_proj or "")[:120])
    warped = gdal.Warp(tmp_out, base, **warp_kwargs)
    if warped is None:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise ValueError(f"gdal.Warp failed for {base}")
    warped = None
    try:
        _validate_warped_geotiff(tmp_out)
        _finalize_warped_geotiff(tmp_out)
    except ValueError:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    _replace_base()
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _is_pixel_space_raster(ds):
    if ds is None:
        return True
    try:
        gt = ds.GetGeoTransform()
    except RuntimeError:
        gt = None
    if not gt or gt == (0.0, 1.0, 0.0, 0.0, 0.0, 1.0):
        return True
    srs = None
    try:
        srs = ds.GetSpatialRef()
    except RuntimeError:
        pass
    if srs is None and abs(gt[1]) >= 0.5 and abs(gt[5]) >= 0.5 and abs(gt[0]) < 100 and abs(gt[3]) < 100:
        return True
    return False


def _has_gcps(ds):
    try:
        return bool(ds and ds.GetGCPCount() and ds.GetGCPCount() > 0)
    except RuntimeError:
        return False


def _warp_raster_via_gcps(base):
    import shutil
    import subprocess
    import tempfile

    from osgeo import gdal

    tmp_dir = tempfile.mkdtemp(prefix="gn_gcp_")
    tmp_out = str(Path(tmp_dir) / "warped_gcp_4326.tif")
    creation = ["TILED=YES", "COMPRESS=LZW", "BIGTIFF=IF_SAFER"]
    cmd = [
        "gdalwarp",
        "-overwrite",
        "-t_srs",
        "EPSG:4326",
        "-order",
        "1",
        "-r",
        "bilinear",
        "-dstalpha",
        "-multi",
        "-wo",
        "NUM_THREADS=ALL_CPUS",
        "-co",
        "TILED=YES",
        "-co",
        "COMPRESS=LZW",
        "-co",
        "BIGTIFF=IF_SAFER",
        base,
        tmp_out,
    ]
    logger.info("GCP gdalwarp: %s", " ".join(cmd))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
    except (OSError, subprocess.TimeoutExpired) as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise ValueError(f"gdalwarp GCP failed to start: {e}") from e
    if proc.returncode != 0 or not Path(tmp_out).exists():
        err = (proc.stderr or proc.stdout or "").strip()
        logger.warning("gdalwarp GCP CLI failed (%s); trying gdal.Warp", err[:500])
        warped = gdal.Warp(
            tmp_out,
            base,
            dstSRS="EPSG:4326",
            format="GTiff",
            creationOptions=creation,
            polynomialOrder=1,
            resampleAlg=gdal.GRA_Bilinear,
            dstAlpha=True,
            multithread=True,
            warpOptions=["NUM_THREADS=ALL_CPUS"],
        )
        if warped is None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise ValueError(f"GCP warp failed for {base}: {err}")
        warped = None
    try:
        _validate_warped_geotiff(tmp_out)
        _finalize_warped_geotiff(tmp_out)
    except ValueError:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    bak = base + ".pre4326.bak"
    try:
        if Path(bak).exists():
            Path(bak).unlink()
        Path(base).replace(bak)
        shutil.move(tmp_out, base)
    except OSError:
        shutil.copy2(tmp_out, base)
    finally:
        for side in (
            Path(base).with_suffix(".tfw"),
            Path(str(base) + ".aux.xml"),
            Path(base).with_suffix(".RPB"),
            Path(base).with_suffix(".rpb"),
        ):
            try:
                if side.exists():
                    side.unlink()
            except OSError:
                pass
        try:
            if Path(bak).exists():
                Path(bak).unlink()
        except OSError:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def ensure_geotiff_epsg4326(files):
    from osgeo import gdal

    base = files.get("base_file")
    if not base or not Path(base).exists():
        return files

    files = dict(files)
    for ext, path in _sidecar_paths_beside_base(base).items():
        key = f"{ext.lstrip('.')}_file"
        files.setdefault(key, str(path))

    _fix_tfw_decimal_commas(base)
    attached = _attach_rpc_sidecars(files, base)
    if attached:
        logger.info("Attached RPC sidecars for %s: %s", base, attached)

    ds = gdal.Open(base)
    if not ds:
        raise ValueError(f"Cannot open GeoTIFF: {base}")

    use_rpc = _has_rpc(ds, base)
    has_gcps = _has_gcps(ds)
    pixel_space = _is_pixel_space_raster(ds)
    src_srs = ds.GetSpatialRef()
    official = _official_epsg(src_srs) if src_srs else None

    logger.info(
        "GeoTIFF georef check %s: rpc=%s gcps=%s pixel_space=%s official=%s",
        Path(base).name,
        use_rpc,
        has_gcps,
        pixel_space,
        official,
    )

    if not pixel_space:
        if official == 4326:
            ds = None
            return files
        if official and official < CUSTOM_EPSG_START and not use_rpc:
            ds = None
            return files

    if pixel_space or use_rpc:
        if use_rpc:
            height = _rpc_height_hint(base, ds=ds, files=files)
            ds = None
            _warp_raster_to_4326(base, use_rpc=True, rpc_height=height)
            files["base_file"] = base
            files["warped_to_epsg4326"] = True
            files["warped_via_rpc"] = True
            files["rpc_height"] = height
        elif has_gcps:
            ds = None
            _warp_raster_via_gcps(base)
            files["base_file"] = base
            files["warped_to_epsg4326"] = True
            files["warped_via_rpc"] = False
            files["warped_via_gcp"] = True
        elif _looks_like_rpc_product(base):
            parent = Path(base).parent
            try:
                neighbors = sorted(p.name for p in parent.iterdir()) if parent.is_dir() else []
            except OSError:
                neighbors = []
            ds = None
            raise ValueError(
                f"{Path(base).name} is DigitalGlobe/Maxar Basic imagery without map georeferencing. "
                f"Need embedded RPC, .RPB, or GCPs. files_keys={sorted(files.keys())}; dir={neighbors}"
            )
        else:
            ds = None
            raise ValueError(f"{Path(base).name} has no map geotransform/CRS/RPC/GCPs")

        check = gdal.Open(base)
        still_pixel = _is_pixel_space_raster(check)
        check = None
        if still_pixel:
            raise ValueError(
                f"After warp, {Path(base).name} is still pixel-space (would become EPSG:404000 in GeoServer)"
            )
        return _drop_sidecar_keys(files)

    src_proj = _raster_source_proj4(ds, files)
    ds = None
    if not src_proj:
        logger.warning("GeoTIFF %s has no usable CRS/RPC; leaving as-is", base)
        return files

    _warp_raster_to_4326(base, src_proj=src_proj, use_rpc=False)
    files["base_file"] = base
    files["warped_to_epsg4326"] = True
    files["warped_via_rpc"] = False
    return _drop_sidecar_keys(files)


def fix_geotiff_handler():
    global _raster_patched
    if _raster_patched:
        return

    from django.db.utils import OperationalError, ProgrammingError

    try:
        from geonode.upload.handlers.geotiff.handler import GeoTiffFileHandler
    except ImportError:
        try:
            from importer.handlers.geotiff.handler import GeoTiffFileHandler
        except ImportError:
            return

    _tiff_optional = ["xml", "sld", "rpb", "rpc", "imd", "til", "tfw"]

    def _tiff_formats():
        return [
            {"label": label, "required_ext": [ext], "optional_ext": list(_tiff_optional)}
            for label, ext in (
                ("TIFF", "tiff"),
                ("TIF", "tif"),
                ("GeoTIFF", "geotiff"),
                ("GeoTIF", "geotif"),
            )
        ]

    @property
    def supported_file_extension_config(self):
        return {
            "id": "tiff",
            "formats": _tiff_formats(),
            "actions": list(getattr(self, "TASKS", {}) or GeoTiffFileHandler.TASKS),
            "type": "raster",
        }

    GeoTiffFileHandler.supported_file_extension_config = supported_file_extension_config

    try:
        from django.conf import settings as dj_settings
        extra = {
            "id": "tiff",
            "formats": _tiff_formats(),
            "actions": list(GeoTiffFileHandler.TASKS.keys()),
            "type": "raster",
        }
        current = list(getattr(dj_settings, "ADDITIONAL_DATASET_FILE_TYPES", []) or [])
        current = [t for t in current if t.get("id") != "tiff"]
        current.append(extra)
        dj_settings.ADDITIONAL_DATASET_FILE_TYPES = current
    except Exception as e:
        logger.debug(e)

    _raster_exts = {"tif", "tiff", "geotiff", "geotif"}

    def _file_ext(value):
        if not value:
            return ""
        name = value if isinstance(value, str) else getattr(value, "name", "") or ""
        return name.rsplit(".", 1)[-1].lower() if "." in name else ""

    def _pick_raster_file(_data):
        base = _data.get("base_file")
        if _file_ext(base) in _raster_exts:
            return base
        for key in (
            "tif_file",
            "tiff_file",
            "geotiff_file",
            "geotif_file",
            "base_file",
        ):
            candidate = _data.get(key)
            if _file_ext(candidate) in _raster_exts:
                return candidate
        for key, value in (_data or {}).items():
            if isinstance(key, str) and key.endswith("_file") and _file_ext(value) in _raster_exts:
                return value
        return base

    @staticmethod
    def can_handle(_data) -> bool:
        base = _pick_raster_file(_data)
        if not base:
            return False
        ext = _file_ext(base)
        action = _data.get("action") or None
        return ext in _raster_exts and action in GeoTiffFileHandler.TASKS

    GeoTiffFileHandler.can_handle = can_handle

    orig_is_valid = getattr(GeoTiffFileHandler, "is_valid", None)
    if orig_is_valid is not None:

        @staticmethod
        def is_valid(files, user=None, **kwargs):
            try:
                return orig_is_valid(files, user, **kwargs)
            except TypeError:
                try:
                    return orig_is_valid(files, user)
                except Exception as e:
                    msg = str(e).lower()
                    if "additional dots" in msg or "dots in the filename" in msg:
                        return True
                    raise
            except Exception as e:
                msg = str(e).lower()
                if "additional dots" in msg or "dots in the filename" in msg:
                    return True
                raise

        GeoTiffFileHandler.is_valid = is_valid

    orig_extract_params = getattr(GeoTiffFileHandler, "extract_params_from_data", None)
    if orig_extract_params is not None:

        @staticmethod
        def extract_params_from_data(_data, action=None):
            raster = _pick_raster_file(_data)
            if raster is not None:
                _data = dict(_data)
                _data["base_file"] = raster
                if isinstance(_data.get("files"), dict):
                    _data["files"] = dict(_data["files"])
                    _data["files"]["base_file"] = raster
            if action is None:
                return orig_extract_params(_data)
            return orig_extract_params(_data, action=action)

        GeoTiffFileHandler.extract_params_from_data = extract_params_from_data

    orig_extract = GeoTiffFileHandler.extract_resource_to_publish
    orig_import = getattr(GeoTiffFileHandler, "import_resource", None)
    _crs_errors = (ValueError, OSError, RuntimeError, OperationalError, ProgrammingError)

    def identify_authority(self, layer):
        try:
            if layer and layer.GetSpatialRef():
                info = resolve_any_crs(layer.GetSpatialRef())
                if info.get("official"):
                    return info["source_srs"]
        except Exception:
            pass
        return "EPSG:4326"

    def extract_resource_to_publish(self, files, action, layer_name, alternate, **kwargs):
        try:
            files = ensure_geotiff_epsg4326(files)
        except _crs_errors as e:
            msg = str(e).lower()
            if "rpc" in msg or "gdalwarp" in msg or "warp" in msg:
                logger.exception("GeoTIFF RPC/CRS warp failed")
                raise
            logger.warning(e)
        resources = orig_extract(self, files, action, layer_name, alternate, **kwargs)
        for resource in resources:
            if files.get("warped_to_epsg4326") or files.get("warped_via_gcp") or files.get("warped_via_rpc"):
                resource["crs"] = "EPSG:4326"
            if files.get("base_file"):
                resource["raster_path"] = files["base_file"]
        return resources

    GeoTiffFileHandler.extract_resource_to_publish = extract_resource_to_publish
    GeoTiffFileHandler.identify_authority = identify_authority

    if orig_import is not None:

        def import_resource(self, files, execution_id, **kwargs):
            try:
                files = ensure_geotiff_epsg4326(files)
            except _crs_errors as e:
                logger.exception("GeoTIFF CRS/RPC/GCP warp failed")
                raise
            return orig_import(self, files, execution_id, **kwargs)

        GeoTiffFileHandler.import_resource = import_resource


    _sidecar_mimes = {"text/plain", "application/octet-stream"}
    _orig_upload_val = getattr(GeoTiffFileHandler, "upload_validation_config", None)

    @property
    def upload_validation_config(self):
        cfg = {
            "tiff": {"mimes": {"image/tiff"}},
            "tif": {"mimes": {"image/tiff"}},
            "geotiff": {"mimes": {"image/tiff"}},
            "geotif": {"mimes": {"image/tiff"}},
        }
        if isinstance(_orig_upload_val, property) and _orig_upload_val.fget:
            try:
                cfg = dict(_orig_upload_val.fget(self) or cfg)
            except Exception:
                pass
        for ext in ("rpb", "rpc", "imd", "til", "tfw"):
            cfg[ext] = {"mimes": set(_sidecar_mimes)}
        return cfg

    if _orig_upload_val is not None or hasattr(GeoTiffFileHandler, "merge_upload_validation_config"):
        GeoTiffFileHandler.upload_validation_config = upload_validation_config
        try:
            GeoTiffFileHandler.merge_upload_validation_config()
        except Exception as e:
            logger.debug(e)
        try:
            from geonode.upload.validation import FileValidationConfigRegistry

            FileValidationConfigRegistry.rebuild()
        except Exception as e:
            logger.debug(e)

    _raster_patched = True