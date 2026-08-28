from django.apps import AppConfig


class MnThesauriPluginConfig(AppConfig):
    name = "mn_thesauri_plugin"

    def ready(self):
        from geonode.metadata.manager import metadata_manager

        from .crs import fix_getname, fix_geotiff_handler, fix_shapefile_handler
        from .handlers import DataFormatHandler, ExternalHandler, MnThesaurusHandler
        from .signals import connect

        metadata_manager.add_handler("external", ExternalHandler)
        metadata_manager.add_handler("mn_thesaurus", MnThesaurusHandler)
        metadata_manager.add_handler("data_format", DataFormatHandler)
        connect()
        fix_getname()
        fix_shapefile_handler()
        fix_geotiff_handler()