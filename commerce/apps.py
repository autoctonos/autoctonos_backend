from django.apps import AppConfig


class CommerceConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'commerce'

    def ready(self):
        from . import checks  # noqa: F401  (registra el check de la configuración de Wompi)
