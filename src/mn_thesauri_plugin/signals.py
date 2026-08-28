import logging
import os
import zipfile

from django.db import transaction
from django.db.models.signals import post_save
from django.db.utils import OperationalError, ProgrammingError

logger = logging.getLogger(__name__)

EXTENSION_FORMAT_MAP = {
    "tif": "GeoTIFF",
    "tiff": "GeoTIFF",
    "geojson": "GeoJSON",
    "json": "GeoJSON",
    "shp": "Shapefile",
    "gpkg": "GeoPackage",
    "csv": "CSV",
    "kml": "KML",
    "kmz": "KMZ",
    "gml": "GML",
    "zip": "ZIP",
    "fgb": "FlatGeobuf",
    "3dtiles": "3D Tiles",
}

CANONICAL_EXT = {
    "tif": "tif",
    "tiff": "tif",
    "geojson": "geojson",
    "json": "geojson",
    "shp": "shp",
    "gpkg": "gpkg",
    "csv": "csv",
    "kml": "kml",
    "kmz": "kmz",
    "gml": "gml",
    "zip": "zip",
    "fgb": "fgb",
    "3dtiles": "3dtiles",
}

SKIP_EXTENSIONS = {
    "xml", "sld", "prj", "dbf", "shx", "cpg", "qmd", "qml",
    "sbn", "sbx", "fbn", "fbx", "ain", "aih", "ixs", "mxs", "atx", "shp.xml",
}

FORMAT_PRIORITY = ("shp", "gpkg", "3dtiles", "fgb", "tif", "kml", "kmz", "gml", "csv", "geojson", "zip")

HANDLER_FORMATS = (
    ("shapefile", "shp"),
    ("geojson", "geojson"),
    ("gpkg", "gpkg"),
    ("geotiff", "tif"),
    ("kml", "kml"),
    ("csv", "csv"),
    ("3dtiles", "3dtiles"),
)

THESAURUS_IDENTIFIER = "data-format"
THESAURUS_TITLE = "Data Format"


def canonical_format(ext):
    if not ext:
        return None
    ext = str(ext).lstrip(".").lower()
    if ext in CANONICAL_EXT:
        return CANONICAL_EXT[ext]
    if ext in EXTENSION_FORMAT_MAP:
        return ext
    return None


def format_label(ext):
    ext = canonical_format(ext) or (ext or "")
    return EXTENSION_FORMAT_MAP.get(ext, ext.upper() if ext else "")


def format_about(ext):
    ext = canonical_format(ext)
    if not ext:
        return None
    return f"geonode:data-format:{ext}"


def should_replace_format(current, new):
    if not new:
        return False
    if not current or current == new:
        return not current
    try:
        return FORMAT_PRIORITY.index(new) < FORMAT_PRIORITY.index(current)
    except ValueError:
        return False


def _pick_best_format(candidates):
    found = {c for c in candidates if c}
    if not found:
        return None
    for fmt in FORMAT_PRIORITY:
        if fmt in found:
            return fmt
    return next(iter(found))


def _ext_from_path(path):
    _, ext = os.path.splitext(str(path or ""))
    raw = ext.lstrip(".").lower()
    if raw in SKIP_EXTENSIONS:
        return None
    return canonical_format(ext)


def _extensions_from_paths(paths):
    exts, zip_paths = [], []
    for loc in paths:
        if not loc:
            continue
        path = str(loc)
        entries = []
        if os.path.isdir(path):
            try:
                entries = [(os.path.join(path, name), name) for name in os.listdir(path)]
            except OSError as e:
                logger.debug("Cannot list %s: %s", path, e)
                continue
        else:
            entries = [(path, path)]
        for full, name in entries:
            canon = _ext_from_path(name)
            if canon == "zip":
                zip_paths.append(full)
                exts.append("zip")
            elif canon:
                exts.append(canon)
    return exts, zip_paths


def _formats_inside_zip(zip_path):
    found = []
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            if any(name.endswith("tileset.json") for name in names):
                found.append("3dtiles")
            for name in names:
                canon = _ext_from_path(name)
                if canon and canon != "zip":
                    found.append(canon)
    except (zipfile.BadZipFile, OSError) as e:
        logger.debug("Could not inspect zip %s: %s", zip_path, e)
    return found


def _asset_paths(resource):
    try:
        from geonode.assets.utils import get_default_asset
    except ImportError:
        return []
    try:
        asset = get_default_asset(resource)
    except Exception as e:
        logger.debug("Could not load default asset: %s", e)
        return []
    if not asset or not getattr(asset, "location", None):
        return []
    loc = asset.location
    return loc if isinstance(loc, list) else [loc]


def _format_from_execution(resource):
    ExecutionRequest = None
    for path in (
        "geonode.resource.models.ExecutionRequest",
        "geonode.upload.models.ExecutionRequest",
        "geonode.base.models.ExecutionRequest",
    ):
        mod, _, name = path.rpartition(".")
        try:
            module = __import__(mod, fromlist=[name])
            ExecutionRequest = getattr(module, name)
            break
        except (ImportError, AttributeError):
            continue
    if ExecutionRequest is None:
        return None
    try:
        req = ExecutionRequest.objects.filter(geonode_resource=resource).order_by("-pk").first()
    except Exception as e:
        logger.debug("ExecutionRequest lookup failed: %s", e)
        return None
    if not req:
        return None
    params = getattr(req, "input_params", None) or {}
    if not isinstance(params, dict):
        return None
    handler = str(params.get("handler_module_path") or params.get("handler") or "").lower()
    for key, fmt in HANDLER_FORMATS:
        if key in handler:
            return fmt
    files = params.get("files") or {}
    if isinstance(files, dict):
        base = files.get("base_file") or files.get("base")
        if base:
            return _ext_from_path(base)
    return None


def _get_extension_from_resource(resource):
    from_exec = _format_from_execution(resource)
    if from_exec:
        return from_exec

    paths = list(getattr(resource, "files", None) or [])
    paths.extend(_asset_paths(resource))
    candidates, zip_paths = _extensions_from_paths(paths)
    for zp in zip_paths:
        candidates.extend(_formats_inside_zip(zp))

    best = _pick_best_format(candidates)
    if best and best != "zip":
        return best
    stored_ext = canonical_format(getattr(resource, "extension", None))
    if stored_ext and stored_ext != "zip":
        return stored_ext
    return best


def register_format_thesaurus():
    from geonode.base.models import Thesaurus, ThesaurusKeyword

    thesaurus, _ = Thesaurus.objects.get_or_create(
        identifier=THESAURUS_IDENTIFIER,
        defaults={
            "title": THESAURUS_TITLE,
            "description": "File format of the dataset",
            "slug": THESAURUS_IDENTIFIER,
            "facet": True,
            "card_min": 0,
            "card_max": 1,
            "order": 100,
        },
    )
    changed = False
    if thesaurus.title != THESAURUS_TITLE:
        thesaurus.title = THESAURUS_TITLE
        changed = True
    if not thesaurus.facet:
        thesaurus.facet = True
        changed = True
    if thesaurus.card_max != 1:
        thesaurus.card_max = 1
        changed = True
    if thesaurus.order < 100:
        thesaurus.order = 100
        changed = True
    if changed:
        thesaurus.save()

    seen = set()
    for ext, label in EXTENSION_FORMAT_MAP.items():
        canon = CANONICAL_EXT.get(ext, ext)
        if canon in seen:
            continue
        seen.add(canon)
        ThesaurusKeyword.objects.get_or_create(
            thesaurus=thesaurus,
            about=format_about(canon),
            defaults={"alt_label": label},
        )
    return thesaurus


def register_external_thesaurus():
    from geonode.base.models import Thesaurus

    thesaurus, _ = Thesaurus.objects.get_or_create(
        identifier="external-wd-whg",
        defaults={
            "title": "External Thesauri",
            "description": "External Thesauri (WikiData & World Historical Gazetteer) Tags",
            "slug": "external-wd-whg",
            "facet": True,
            "card_min": 0,
            "card_max": -1,
            "order": 95,
        },
    )
    changed = False
    if thesaurus.title != "External Thesauri":
        thesaurus.title = "External Thesauri"
        changed = True
    if not thesaurus.facet:
        thesaurus.facet = True
        changed = True
    if changed:
        thesaurus.save()
    return thesaurus


def register_mn_thesaurus():
    from geonode.base.models import Thesaurus

    thesaurus, _ = Thesaurus.objects.get_or_create(
        identifier="mn-thesaurus",
        defaults={
            "title": "Mare Nostrum Lab Thesaurus",
            "description": "Mare Nostrum Lab Thesaurus Tags",
            "slug": "mn-thesaurus",
            "facet": True,
            "card_min": 0,
            "card_max": -1,
            "order": 90,
        },
    )
    changed = False
    if thesaurus.title != "Mare Nostrum Lab Thesaurus":
        thesaurus.title = "Mare Nostrum Lab Thesaurus"
        changed = True
    if not thesaurus.facet:
        thesaurus.facet = True
        changed = True
    if changed:
        thesaurus.save()
    return thesaurus


def _get_or_create_format_keyword(ext):
    from geonode.base.models import ThesaurusKeyword

    ext = canonical_format(ext)
    if not ext:
        return None
    thesaurus = register_format_thesaurus()
    about = format_about(ext)
    label = format_label(ext)
    keyword, _ = ThesaurusKeyword.objects.get_or_create(
        thesaurus=thesaurus,
        about=about,
        defaults={"alt_label": label},
    )
    if keyword.alt_label != label:
        keyword.alt_label = label
        keyword.save(update_fields=["alt_label"])
    return keyword


def get_stored_data_format(resource):
    try:
        tk = resource.tkeywords.filter(thesaurus__identifier=THESAURUS_IDENTIFIER).first()
    except Exception as e:
        logger.debug("Could not read thesaurus data_format: %s", e)
        return ""
    if tk and tk.about:
        return canonical_format(tk.about.rsplit(":", 1)[-1]) or ""
    return ""


def set_data_format_metadata(resource, ext):
    ext = canonical_format(ext)
    if not ext:
        return
    try:
        keyword = _get_or_create_format_keyword(ext)
        if keyword is None:
            return
        old = resource.tkeywords.filter(thesaurus__identifier=THESAURUS_IDENTIFIER)
        to_remove = old.exclude(pk=keyword.pk)
        if to_remove.exists():
            resource.tkeywords.remove(*to_remove)
        if not resource.tkeywords.filter(pk=keyword.pk).exists():
            resource.tkeywords.add(keyword)
        logger.info("Set data_format=%s for resource pk=%s", ext, resource.pk)
    except Exception as e:
        logger.warning("Could not set data_format for pk=%s: %s", resource.pk, e)


def apply_data_format(resource_pk):
    from geonode.base.models import ResourceBase

    try:
        resource = ResourceBase.objects.filter(pk=resource_pk).first()
    except (OperationalError, ProgrammingError) as e:
        logger.debug("apply data_format skipped (db): %s", e)
        return
    if not resource or getattr(resource, "resource_type", None) != "dataset":
        return
    current = get_stored_data_format(resource)
    ext = _get_extension_from_resource(resource)
    if not ext:
        return
    if current and not should_replace_format(current, ext):
        return
    set_data_format_metadata(resource, ext)


def resource_post_save(sender, instance, created, **kwargs):
    if getattr(instance, "resource_type", None) not in (None, "dataset"):
        return
    pk = getattr(instance, "pk", None)
    if pk:
        transaction.on_commit(lambda: apply_data_format(pk))


def link_post_save(sender, instance, **kwargs):
    resource = getattr(instance, "resource", None)
    if not resource or getattr(resource, "resource_type", None) != "dataset":
        return
    pk = resource.pk
    transaction.on_commit(lambda: apply_data_format(pk))


def connect():
    from geonode.base.models import Link, ResourceBase
    from geonode.layers.models import Dataset

    post_save.connect(resource_post_save, sender=Dataset, weak=False)
    post_save.connect(resource_post_save, sender=ResourceBase, weak=False)
    post_save.connect(link_post_save, sender=Link, weak=False)
    try:
        register_format_thesaurus()
        register_external_thesaurus()
        register_mn_thesaurus()
    except (OperationalError, ProgrammingError):
        pass
