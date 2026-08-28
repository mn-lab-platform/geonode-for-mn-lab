import logging

import requests
from django.conf import settings
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from geonode.base.models import ResourceBase, Thesaurus, ThesaurusKeyword

logger = logging.getLogger(__name__)

WD_SPARQL = "https://query.wikidata.org/sparql"
WHG_INDEX = "https://whgazetteer.org/api/index/"
MN_SPARQL = "https://thesaurus.mn.cenagis.edu.pl/sparql"
HTTP_TIMEOUT = 15
USER_AGENT = "GeoNode-MN"


def _sparql_escape(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def _clamp_limit(value, default, maximum=50):
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(limit, maximum))


def _ssl_verify():
    return getattr(settings, "MN_THESAURUS_SSL_VERIFY", True)


class ExternalViewSet(ViewSet):
    def _search_wikidata(self, query, lang="en", limit=1):
        sparql_query = f"""
            SELECT ?item ?itemLabel ?itemDescription WHERE {{
                SERVICE wikibase:mwapi {{
                    bd:serviceParam wikibase:endpoint "www.wikidata.org";
                                    wikibase:api "EntitySearch";
                                    mwapi:search "{_sparql_escape(query)}";
                                    mwapi:language "{_sparql_escape(lang)}".
                    ?item wikibase:apiOutputItem mwapi:item.
                }}
                FILTER (
                    EXISTS {{ ?item wdt:P625 ?location . }}
                    ||
                    EXISTS {{
                        VALUES ?allowed_types {{ wd:Q839954 wd:Q799042 wd:Q220659 }}
                        ?item wdt:P31/wdt:P279* ?allowed_types .
                    }}
                )
                SERVICE wikibase:label {{ bd:serviceParam wikibase:language "{_sparql_escape(lang)},en". }}
            }} LIMIT {limit}
        """
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/sparql-results+json",
        }
        try:
            r = requests.get(
                WD_SPARQL,
                params={"query": sparql_query, "format": "json"},
                headers=headers,
                timeout=HTTP_TIMEOUT,
            )
            r.raise_for_status()
            data = r.json()
        except (requests.RequestException, ValueError) as e:
            logger.warning("Wikidata search failed: %s", e)
            return []

        results = []
        for row in data.get("results", {}).get("bindings", []):
            item_url = row.get("item", {}).get("value", "")
            item_id = item_url.split("/")[-1]
            if not item_id:
                continue
            results.append({
                "id": "wd:" + item_id,
                "label": row.get("itemLabel", {}).get("value", item_id),
                "description": row.get("itemDescription", {}).get("value", "No description"),
            })
        return results

    def _whg_entity(self, item_id, headers, token):
        if not token:
            return {}
        url = f"https://whgazetteer.org/entity/place:{item_id}/api"
        try:
            res = requests.get(
                url,
                params={"token": token},
                headers=headers,
                timeout=10,
            )
            res.raise_for_status()
            return res.json()
        except (requests.RequestException, ValueError) as e:
            logger.debug("WHG entity %s failed: %s", item_id, e)
            return {}

    def _search_whgazetteer(self, query):
        token = getattr(settings, "WHG_API_TOKEN", "") or ""
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        try:
            r = requests.get(
                WHG_INDEX,
                params={"name": query},
                headers=headers,
                timeout=HTTP_TIMEOUT,
            )
            r.raise_for_status()
            data = r.json()
        except (requests.RequestException, ValueError) as e:
            logger.warning("WHG search failed: %s", e)
            return []

        results = []
        for feature in data.get("features", [])[:10]:
            properties = feature.get("properties", {})
            item_id = properties.get("place_id") or feature.get("id")
            if not item_id or not feature.get("geometry"):
                continue

            label = properties.get("title") or str(item_id)
            dataset = properties.get("dataset", "no dataset")
            types = feature.get("types") or properties.get("placetypes") or []
            place_type = types[0] if types else "unknown"
            src_id = properties.get("source_id", "")
            parts_of = []

            entitydata = self._whg_entity(item_id, headers, token)
            if entitydata:
                props = entitydata.get("properties", {})
                dataset = props.get("dataset", dataset)
                src_id = props.get("src_id", src_id)
                types = entitydata.get("types") or []
                if types:
                    first = types[0]
                    place_type = first.get("label") or first.get("sourceLabel") or place_type
                for rel in entitydata.get("relations") or []:
                    if rel.get("relation_type") != "gvp:broaderPartitive":
                        continue
                    rel_label = rel.get("label")
                    if rel_label and rel_label != "World":
                        parts_of.append(rel_label)

            related = f"part of: {', '.join(parts_of)}\n" if parts_of else ""
            results.append({
                "id": f"whg:{item_id}",
                "label": label,
                "description": f"{related}Type of place: {place_type}, {dataset} id:{src_id}",
            })
        return results

    def list(self, request):
        return Response({"message": "Thesauri for GeoNode MN"})

    @action(detail=False, methods=["get"])
    def search(self, request):
        query = request.query_params.get("q", "")
        if not query:
            return Response({"results": []})

        limit = _clamp_limit(request.query_params.get("limit", 1), default=1)
        gazetteers = [
            g.strip()
            for g in request.query_params.get("g", "").split(",")
            if g.strip()
        ]

        if not gazetteers or "wd" in gazetteers:
            ret = self._search_wikidata(query, limit=limit)
        else:
            ret = []
        if "whg" in gazetteers:
            ret += self._search_whgazetteer(query)

        results = [
            {
                "id": item.get("id"),
                "label": item.get("label", item.get("id")),
                "description": item.get("description", ""),
            }
            for item in ret
        ]
        return Response({"results": results})

    @action(detail=False, methods=["post"])
    def add_tags(self, request):
        keywords = request.data.get("keywords", [])
        resource_id = request.data.get("resource_id")
        if not resource_id:
            return Response({"status": "error", "message": "no resource id"}, status=400)

        try:
            resource = ResourceBase.objects.get(pk=resource_id)
        except ResourceBase.DoesNotExist:
            return Response({"status": "error", "message": "no resource with this id"}, status=404)

        try:
            thesaurus = Thesaurus.objects.get(identifier="external-wd-whg")
        except Thesaurus.DoesNotExist:
            return Response({"status": "error", "message": "no thesaurus"}, status=400)

        added = []
        for item in keywords:
            item_id = item.get("id", "")
            label = item.get("label", item_id)
            if not item_id:
                continue
            if item_id.startswith("https"):
                uri = item_id
            elif item_id.startswith("wd:"):
                uri = f"https://www.wikidata.org/wiki/{item_id.split(':', 1)[1]}"
            elif item_id.startswith("whg:"):
                uri = f"https://whgazetteer.org/places/{item_id.split(':', 1)[1]}/detail"
            else:
                continue
            tk, _ = ThesaurusKeyword.objects.get_or_create(
                thesaurus=thesaurus,
                alt_label=f"{label} [{item_id}]",
                about=uri,
            )
            resource.tkeywords.add(tk)
            added.append(tk)

        return Response({
            "status": "success",
            "message": f"Added {len(added)} tags to resource {resource.title}",
            "keywords": keywords,
        }, status=status.HTTP_200_OK)


class MnThesaurusViewSet(ViewSet):
    def _search_mn(self, query, limit=10):
        q = _sparql_escape(query)
        sparql_query = f"""
            SELECT DISTINCT ?item ?label ?desc WHERE {{
            ?item rdfs:label ?label .
            FILTER(CONTAINS(LCASE(STR(?label)), LCASE("{q}")))
            FILTER(?label != "-")
            OPTIONAL {{
                ?item schema:description ?desc .
                FILTER(LANG(?desc) = "en" || LANG(?desc) = "pl" || LANG(?desc) = LANG(?label))
            }}
            }} LIMIT {limit}
        """
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/sparql-results+json",
        }
        verify = _ssl_verify()
        try:
            r = requests.get(
                MN_SPARQL,
                params={"query": sparql_query, "format": "json"},
                headers=headers,
                timeout=30,
                verify=verify,
            )
            if r.status_code >= 400:
                r = requests.post(
                    MN_SPARQL,
                    data={"query": sparql_query, "format": "json"},
                    headers=headers,
                    timeout=30,
                    verify=verify,
                )
            r.raise_for_status()
            data = r.json()
        except requests.RequestException as e:
            logger.warning("mn sparql failed: %s", e)
            return [], str(e)
        except ValueError as e:
            logger.warning("mn sparql bad json: %s", e)
            return [], f"bad json: {e}"

        results = []
        seen = set()
        for row in data.get("results", {}).get("bindings", []):
            item_url = row.get("item", {}).get("value", "")
            if not item_url or item_url in seen or "/entity/" not in item_url:
                continue
            seen.add(item_url)
            results.append({
                "id": item_url,
                "label": row.get("label", {}).get("value", item_url.split("/")[-1]),
                "description": row.get("desc", {}).get("value", "No description"),
            })
        return results, None

    def list(self, request):
        return Response({"message": "MN Thesaurus for GeoNode"})

    @action(detail=False, methods=["get"])
    def search(self, request):
        query = request.query_params.get("q", "")
        if not query:
            return Response({"results": []})

        limit = _clamp_limit(request.query_params.get("limit", 10), default=10)
        ret, err = self._search_mn(query, limit=limit)
        payload = {
            "results": [
                {
                    "id": item.get("id"),
                    "label": item.get("label", item.get("id")),
                    "description": item.get("description", ""),
                }
                for item in ret
            ]
        }
        if err:
            payload["error"] = err
        return Response(payload)

    @action(detail=False, methods=["post"])
    def add_tags(self, request):
        keywords = request.data.get("keywords", [])
        resource_id = request.data.get("resource_id")
        if not resource_id:
            return Response({"status": "error", "message": "no resource id"}, status=400)

        try:
            resource = ResourceBase.objects.get(pk=resource_id)
        except ResourceBase.DoesNotExist:
            return Response({"status": "error", "message": "no resource with this id"}, status=404)

        try:
            thesaurus = Thesaurus.objects.get(identifier="mn-thesaurus")
        except Thesaurus.DoesNotExist:
            return Response({"status": "error", "message": "no thesaurus"}, status=400)

        added = []
        for item in keywords:
            item_id = item.get("id", "")
            label = item.get("label", item_id)
            if not item_id:
                continue
            short_id = item_id.split("/")[-1] if item_id.startswith("http") else item_id
            tk, _ = ThesaurusKeyword.objects.get_or_create(
                thesaurus=thesaurus,
                alt_label=f"{label} [{short_id}]",
                about=item_id,
            )
            resource.tkeywords.add(tk)
            added.append(tk)

        return Response({
            "status": "success",
            "message": f"Added {len(added)} tags to resource {resource.title}",
            "keywords": keywords,
        }, status=status.HTTP_200_OK)
