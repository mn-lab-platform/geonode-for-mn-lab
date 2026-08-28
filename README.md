# GeoNode - Repository for Mare Nostrum Lab Platform

This is a fork of the [GeoNode Project](https://github.com/GeoNode/geonode-project) modified for deployment as Spatial Data Repository on the Mare Nostrum Lab Platform.

> [!IMPORTANT]  
> ** This fork adds following features to the original GeoNode project:**
> * Custom thesauri support (Mare Nostrum Lab Thesaurus, WikiData, World Historical Gazetteer, Data Format).
> * Support for local coordinate reference systems (CRS).

## Custom Plugin: `mn_thesauri_plugin`
This fork implements a dedicated Django app injected into `INSTALLED_APPS` to handle the thesauri and CRS logic. The module includes the following structure:
* `apps.py`: Defines the `AppConfig` class (`MnThesauriPluginConfig`) for the plugin, configuring initialization steps upon startup.
* `crs.py`: Manages coordinate reference systems, including parsing `.prj` files, registering custom local EPSG codes in GeoServer and PostGIS, and dynamically patching GeoNode's `ShapeFileHandler` (`ogr2ogr` commands and metadata extraction) to handle non-standard CRSes.
* `handlers.py`: Contains custom `MetadataHandler` classes (`DataFormatHandler`, `ExternalHandler`, `MnThesaurusHandler`) that inject custom UI schemas into the GeoNode frontend and handle metadata updates for resources based on user input or automated format detection.
* `signals.py`: Handles Django `post_save` signals to automatically detect and assign format metadata (e.g., GeoTIFF, Shapefile, CSV) when a dataset or resource link is saved, and ensures the required custom thesauri are registered in the database.
* `urls.py`: Defines the API routing for the plugin, mapping endpoints to the `ExternalViewSet` and `MnThesaurusViewSet` using Django REST Framework routers.
* `views.py`: Implements API viewsets that query external SPARQL endpoints (Wikidata, Mare Nostrum) and the World Historical Gazetteer API to provide autocomplete suggestions and tag resources with selected keywords.

## Quick Start 

Deploying the platform requires just two steps: generating your configuration and spinning up the containers.

### 1. Configure the Environment
An `.env` file is required to run the application. Use the `create-envfile.py` script to generate it from the template. 

You can pass arguments directly via CLI:
```bash
python create-envfile.py \
  --hostname localhost \
  --env_type prod \
  --geonodepwd <your_gn_password> \
  --geoserverpwd <your_gs_password> \
  --pgpwd <your_pg_password> \
  --dbpwd <your_db_password> \
  --geodbpwd <your_geodb_password> \
  --clientid <your_client_id> \
  --clientsecret <your_client_secret>
```

**Variables you must edit or provide:**

* **Hostname**: Your domain or `localhost`.
* **Passwords**: Admin passwords for GeoNode and GeoServer, plus database passwords (PostgreSQL, GeoNode DB, GeoDB).
* **OAuth2 Credentials**: Client ID and Client Secret.

Alternatively, you can provide an absolute path to a JSON file containing all configuration values using the `-f` flag.

### 2. Start the Services

Once your `.env` is fully configured, build and run all required containers in the background:

```bash
docker compose up --build -d
```
Give it a few minutes to initialize the database and core services. Access the site at the hostname you specified in step one.