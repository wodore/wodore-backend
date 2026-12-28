"""App configuration for basemaps."""

from collections.abc import Sequence
from typing import Any, override

from django.apps import AppConfig
from django.core.checks import CheckMessage, Error, Tags, register


class BasemapsConfig(AppConfig):
    """Basemaps: map layer catalog and style serving."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "server.apps.basemaps"
    verbose_name = "Basemaps & Overlays"

    @override
    def ready(self) -> None:
        """Env-registry edits flip layer availability at runtime.

        Reset the availability warning memo and drop the catalog
        version cache whenever an ``envvars.EnvVar`` row changes (the
        row snapshot itself is invalidated by ``envvars.registry``).
        String senders keep the import graph lazy.
        """
        from django.db.models.signals import post_delete, post_save

        from .api import _registry_changed

        post_save.connect(
            _registry_changed,
            sender="envvars.envvar",
            dispatch_uid="basemaps.envvar-changed",
        )
        post_delete.connect(
            _registry_changed,
            sender="envvars.envvar",
            dispatch_uid="basemaps.envvar-changed",
        )


#: Check id of :func:`check_reserved_parameter_prefix`.
RESERVED_PREFIX_CHECK_ID = "basemaps.E001"


@register(Tags.database)
def check_reserved_parameter_prefix(
    app_configs: Sequence[AppConfig] | None = None, **kwargs: Any
) -> list[CheckMessage]:
    """Report ``MapParameter`` rows whose slug starts with ``layer.``.

    The prefix belongs to style-template binding tokens (openspec
    map-style-templates D10): ``{{layer.<key>}}`` is always a binding, so
    a parameter under that prefix could never be linked or resolved. New
    rows are rejected by ``MapParameter.clean()`` and the seed gate; this
    database-tagged check reports EXISTING ones (it runs where database
    checks run — ``manage.py check --database``, ``migrate``).
    """
    if app_configs is not None and not any(
        config.label == "basemaps" for config in app_configs
    ):
        return []
    from django.db import connection

    from .models import MapParameter

    # `migrate` runs the database checks before its first migration: on a
    # database without the table yet (empty DB, fresh template) the query
    # below would abort the migrate with "relation … does not exist".
    table = MapParameter._meta.db_table
    if table not in connection.introspection.table_names():
        return []

    return [
        Error(
            f"MapParameter {param.slug!r} uses the reserved 'layer.' prefix — "
            "{{layer.<key>}} tokens are style-template bindings, so the "
            "parameter can never be linked or resolved.",
            hint=(
                "Rename the parameter and every {{…}} reference to it, or delete it."
            ),
            obj=param,
            id=RESERVED_PREFIX_CHECK_ID,
        )
        for param in MapParameter.objects.filter(slug__startswith="layer.").order_by(
            "slug"
        )
    ]
