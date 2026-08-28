import logging

from geonode.base.models import Thesaurus, ThesaurusKeyword
from geonode.metadata.handlers.abstract import MetadataHandler

from .signals import (
    THESAURUS_IDENTIFIER,
    THESAURUS_TITLE,
    _get_extension_from_resource,
    format_about,
    get_stored_data_format,
    set_data_format_metadata,
    should_replace_format,
)

logger = logging.getLogger(__name__)


def _strip_thesaurus_from_tkeywords(jsonschema, identifier):
    tkeywords = jsonschema.get("properties", {}).get("tkeywords", {})
    tkeywords_props = tkeywords.get("properties", {})
    tkeywords_props.pop(identifier, None)


def _keyword_array_schema(thesaurus, handler_id, css_class, fallback_title, fallback_desc):
    schema = {
        "type": "array",
        "title": thesaurus.title or fallback_title,
        "description": thesaurus.description or fallback_desc,
        "default": [],
        "items": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "title": "keyword id"},
                "label": {"type": "string", "title": "Label"},
            },
        },
        "ui:options": {
            "classNames": css_class,
            "geonode-ui:autocomplete": f"/api/v2/metadata/autocomplete/thesaurus/{thesaurus.id}/keywords",
        },
        "geonode:handler": handler_id,
    }
    if getattr(thesaurus, "card_max", -1) != -1:
        schema["maxItems"] = thesaurus.card_max
    return schema


def _keywords_payload(resource, identifier):
    rows = []
    for tk in resource.tkeywords.filter(thesaurus__identifier=identifier):
        if not tk.about:
            continue
        rows.append({"id": tk.about, "label": tk.alt_label or tk.about})
    return rows


def _sync_keywords(resource, thesaurus, uris):
    new_keywords = ThesaurusKeyword.objects.filter(thesaurus=thesaurus, about__in=uris)
    old_keywords = resource.tkeywords.filter(thesaurus=thesaurus)
    to_remove = old_keywords.exclude(about__in=uris)
    if to_remove.exists():
        resource.tkeywords.remove(*to_remove)
    if new_keywords.exists():
        resource.tkeywords.add(*new_keywords)


class DataFormatHandler(MetadataHandler):
    def update_schema(self, jsonschema, context, lang=None):
        try:
            thesaurus = Thesaurus.objects.get(identifier=THESAURUS_IDENTIFIER)
        except Thesaurus.DoesNotExist:
            logger.warning("no thesaurus '%s'", THESAURUS_IDENTIFIER)
            return jsonschema

        schema = _keyword_array_schema(
            thesaurus,
            "data_format",
            "data-format-select-container",
            THESAURUS_TITLE,
            "File format of the uploaded dataset",
        )
        schema["maxItems"] = 1
        self._add_subschema(jsonschema, "data_format_keywords", schema, after_what="external_keywords")
        _strip_thesaurus_from_tkeywords(jsonschema, THESAURUS_IDENTIFIER)
        return jsonschema

    def get_jsonschema_instance(self, resource, field_name, context, errors, lang=None):
        if field_name != "data_format_keywords":
            return None
        try:
            stored = get_stored_data_format(resource)
            detected = _get_extension_from_resource(resource)
            if detected and should_replace_format(stored, detected):
                set_data_format_metadata(resource, detected)
            payload = _keywords_payload(resource, THESAURUS_IDENTIFIER)
            if payload:
                return payload
            if detected:
                set_data_format_metadata(resource, detected)
                return [{"id": format_about(detected), "label": detected}]
            return []
        except Exception as e:
            logger.warning("DataFormatHandler.get_jsonschema_instance failed: %s", e)
            return []

    def update_resource(self, resource, field_name, json_instance, context, errors, **kwargs):
        if field_name != "data_format_keywords":
            return
        try:
            thesaurus = Thesaurus.objects.get(identifier=THESAURUS_IDENTIFIER)
        except Thesaurus.DoesNotExist:
            return

        data = json_instance.get(field_name, []) or []
        uris = [item.get("id") for item in data if isinstance(item, dict) and item.get("id")]
        if not uris:
            ext = _get_extension_from_resource(resource)
            if ext:
                set_data_format_metadata(resource, ext)
            return
        _sync_keywords(resource, thesaurus, uris)


class ExternalHandler(MetadataHandler):
    identifier = "external-wd-whg"

    def update_schema(self, jsonschema, context, lang=None):
        try:
            thesaurus = Thesaurus.objects.get(identifier=self.identifier)
        except Thesaurus.DoesNotExist:
            logger.warning("no thesaurus '%s'", self.identifier)
            return jsonschema

        schema = _keyword_array_schema(
            thesaurus,
            "external",
            "external-select-container",
            "External Thesauri",
            "External Thesauri Tags",
        )
        self._add_subschema(jsonschema, "external_keywords", schema, after_what="tkeywords")
        _strip_thesaurus_from_tkeywords(jsonschema, self.identifier)
        return jsonschema

    def get_jsonschema_instance(self, resource, field_name, context, errors, lang=None):
        return _keywords_payload(resource, self.identifier)

    def update_resource(self, resource, field_name, json_instance, context, errors, **kwargs):
        try:
            thesaurus = Thesaurus.objects.get(identifier=self.identifier)
        except Thesaurus.DoesNotExist:
            return

        uris = []
        for item in json_instance.get(field_name, []) or []:
            if not isinstance(item, dict):
                continue
            item_id = item.get("id") or ""
            if not item_id:
                continue
            if item_id.startswith("https"):
                uris.append(item_id)
            elif ":" in item_id:
                uris.append(f"https://www.wikidata.org/wiki/{item_id.split(':', 1)[1]}")
        _sync_keywords(resource, thesaurus, uris)


class MnThesaurusHandler(MetadataHandler):
    identifier = "mn-thesaurus"

    def update_schema(self, jsonschema, context, lang=None):
        try:
            thesaurus = Thesaurus.objects.get(identifier=self.identifier)
        except Thesaurus.DoesNotExist:
            logger.warning("no thesaurus '%s'", self.identifier)
            return jsonschema

        schema = _keyword_array_schema(
            thesaurus,
            "mn_thesaurus",
            "mn-thesaurus-select-container",
            "MN Thesaurus",
            "MN Thesaurus Tags",
        )
        self._add_subschema(jsonschema, "mn_thesaurus_keywords", schema, after_what="tkeywords")
        _strip_thesaurus_from_tkeywords(jsonschema, self.identifier)
        return jsonschema

    def get_jsonschema_instance(self, resource, field_name, context, errors, lang=None):
        return _keywords_payload(resource, self.identifier)

    def update_resource(self, resource, field_name, json_instance, context, errors, **kwargs):
        try:
            thesaurus = Thesaurus.objects.get(identifier=self.identifier)
        except Thesaurus.DoesNotExist:
            return

        uris = []
        for item in json_instance.get(field_name, []) or []:
            if not isinstance(item, dict):
                continue
            item_id = item.get("id") or ""
            if item_id:
                uris.append(item_id)
        _sync_keywords(resource, thesaurus, uris)
