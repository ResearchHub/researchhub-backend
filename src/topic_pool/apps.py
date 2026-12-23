from django.apps import AppConfig


class TopicPoolConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "topic_pool"

    def ready(self):
        import topic_pool.signals  # noqa: F401
