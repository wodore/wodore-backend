"""Unfold admin for the basemaps catalog.

JSONFields (``style``, ``config``, …) render through the repo-wide
``jsoneditor`` widget (INSTALLED_APPS) — the "variable-aware" editor is
a follow-up once parameters settle. The MapLayer change page gets a
live style preview (MapLibre GL, resolved mode) via ``<id>/preview/``.

Style templates (openspec ``map-style-templates``, design D11) keep
that live-editing model one level up: the template page edits the
template document and its ``bindings_schema`` in CodeMirror, previews
it bound for a chosen bound layer (or the schema defaults) on a
basemap, with a variables panel per schema key; a template-bound layer
page edits its bindings, shows the bound document read-only and the
same live preview, and offers **Detach from template** (the bound
document becomes the row's own inline style). The inline style editor
is not offered on bound rows, the bindings editor not on inline rows.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, override

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import ProtectedError, QuerySet
from django.forms import ModelForm
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import URLPattern, path, reverse
from django.utils.html import format_html
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from unfold.decorators import display

from server.apps.manager.admin import ModelAdmin

from . import binding
from .models import (
    MapCoverage,
    MapLayer,
    MapLayerAttribution,
    MapLayerCategory,
    MapLayerParameter,
    MapLegend,
    MapLegendItem,
    MapLegendLink,
    MapLegendSection,
    MapParameter,
    MapSlot,
    MapStyleTemplate,
    TileAssetVersion,
)
from .resolution import style_endpoint_url

if TYPE_CHECKING:
    # django-stubs' fieldset aliases (type-check only — no runtime import)
    from django.contrib.admin.options import _FieldOpts, _FieldsetSpec
    from django.utils.functional import _StrOrPromise

#: Initial map zoom of the live editors — at the subject's floor (the
#: "accommodations invisible at a z7 country view" lesson), clamped.
_EDITOR_MIN_ZOOM = 9
_EDITOR_MAX_ZOOM = 12


def detach_layer(layer: MapLayer) -> dict[str, Any]:
    """Turn a template-bound row into an inline one (design D4).

    The currently bound document becomes the row's own ``style``, the
    template's rules ``version`` and styl ignore list are recorded, and
    the template reference and bindings are cleared — the layer keeps
    rendering identically and becomes independently editable. The seed
    never re-attaches a detached row on its own (D7). Raises
    :class:`binding.BindingError` when the row binds no template or its
    bound document cannot be produced (the row is then left untouched);
    returns the document.
    """
    template = layer.style_template
    if template is None:
        raise binding.BindingError(f"{layer} binds no style template")
    document = layer.effective_style()
    if document is None:  # pragma: no cover — a bound row has a document
        raise binding.BindingError(f"{layer} binds no style template")
    layer.style = document
    layer.version = template.version
    layer.styl_ignored_rules = template.styl_ignored_rules
    layer.style_template = None
    layer.style_bindings = None
    layer.save()
    return document


def _pretty(document: Any) -> str:
    return json.dumps(document, indent=2, ensure_ascii=False)


def _editor_zoom(min_zoom: float | None) -> float:
    """Open the preview AT the layer's zoom floor — a z7 country view
    renders nothing for close-up overlays and reviewers think the
    layer is broken."""
    floor = min_zoom if min_zoom is not None else _EDITOR_MIN_ZOOM
    return min(max(floor + 0.5, _EDITOR_MIN_ZOOM), _EDITOR_MAX_ZOOM)


def _editor_config(mode: str, **fields: Any) -> dict[str, Any]:
    """The live editor's config (``json_script`` → one shared JS).

    ``mode`` selects the preview shape (``preview.py``): ``layer`` (an
    inline document), ``bound`` (a bound row's bindings), ``template``.
    ``promote``/``editor_after`` drive the shared tab-promotion script
    (fieldsets located by a field they contain — the slug Unfold derives
    from the heading follows the active language, a field id does not).
    """
    return {"mode": mode, **fields}


_PROMOTE_LABEL = gettext("Editor")


def _style_source_label(layer: MapLayer) -> str:
    """inline / template / external — who owns the row's document."""
    if layer.is_bound:
        template = layer.style_template
        return gettext("template: %s") % (template.slug if template else "?")
    if layer.style is not None:
        return gettext("inline")
    if layer.style_url:
        return gettext("external")
    return "—"


def _seed_state_label(state: str) -> str:
    """The derived ownership state towards ``map_seed`` (D7) as shown in
    the admin — the same three labels on template and layer rows."""
    if state == "seeded":
        return gettext("Seeded")
    if state == "customized":
        return gettext("Customized")
    return gettext("Not seeded")


class MapLayerParameterInline(admin.TabularInline[MapLayerParameter, MapLayer]):
    """Parameter links with per-layer default override."""

    model = MapLayerParameter
    tab = True
    verbose_name_plural = _("Parameters")
    extra = 0
    autocomplete_fields = ("parameter",)


class MapLayerCategoryInline(admin.TabularInline[MapLayerCategory, MapLayer]):
    """Category links (filters/legends)."""

    model = MapLayerCategory
    tab = True
    verbose_name_plural = _("Categories")
    extra = 0
    autocomplete_fields = ("category",)


class MapLayerAttributionInline(admin.TabularInline[MapLayerAttribution, MapLayer]):
    """Ordered attribution links to organizations."""

    model = MapLayerAttribution
    tab = True
    verbose_name_plural = _("Attributions")
    extra = 0
    autocomplete_fields = ("organization",)


class MapLegendItemInline(admin.TabularInline[MapLegendItem, MapLegendSection]):
    """Static legend items (colors/widths may hold parameter tokens)."""

    model = MapLegendItem
    tab = True
    extra = 0


class MapLegendSectionInline(admin.TabularInline[MapLegendSection, MapLegend]):
    """Legend sections on the legend admin."""

    model = MapLegendSection
    tab = True
    extra = 0
    autocomplete_fields = ("category",)
    show_change_link = True


class MapLegendLinkInline(admin.TabularInline[MapLegendLink, MapLegend]):
    """Ordered external links on the legend admin."""

    model = MapLegendLink
    tab = True
    extra = 0
    autocomplete_fields = ("link",)


@admin.register(MapLegend)
class MapLegendAdmin(ModelAdmin):
    """Legend curation: sections (category-driven or static), links."""

    list_display = ("__str__", "section_count", "layer_count")
    search_fields = ("title", "sections__title", "sections__items__label")
    inlines = (
        MapLegendSectionInline,
        MapLegendLinkInline,
    )

    @display(description=_("Sections"))
    def section_count(self, obj: MapLegend) -> int:
        return MapLegendSection.objects.filter(legend=obj).count()

    @display(description=_("Layers"))
    def layer_count(self, obj: MapLegend) -> int:
        return MapLayer.objects.filter(legend=obj).count()


@admin.register(MapLegendSection)
class MapLegendSectionAdmin(ModelAdmin):
    """Section detail admin (items inline)."""

    list_display = ("__str__", "legend", "type", "order", "category")
    list_filter = ("type",)
    autocomplete_fields = ("legend", "category")
    inlines = (MapLegendItemInline,)


@admin.register(MapSlot)
class MapSlotAdmin(ModelAdmin):
    """Slot lookup admin."""

    list_display = ("slug", "label_i18n", "order")
    list_editable = ("order",)
    search_fields = ("slug", "label")


@admin.register(MapParameter)
class MapParameterAdmin(ModelAdmin):
    """Parameter registry admin."""

    list_display = ("slug", "kind", "label_i18n", "default_preview")
    list_filter = ("kind",)
    search_fields = ("slug", "label", "description")

    @display(description=_("Default"))
    def default_preview(self, obj: MapParameter) -> str:
        default = obj.default
        text = repr(default)
        return text if len(text) <= 80 else f"{text[:77]}…"


@admin.register(MapCoverage)
class MapCoverageAdmin(ModelAdmin):
    """Coverage polygon admin (raw geometry; map widget with WEP010 ph1)."""

    list_display = ("slug", "name", "bbox_display")
    search_fields = ("slug", "name")

    @display(description=_("Bbox (W,S,E,N)"))
    def bbox_display(self, obj: MapCoverage) -> str:
        bbox = obj.bbox
        return ", ".join(f"{coord:.3f}" for coord in bbox) if bbox else "—"


class _BoundLayerForm(forms.ModelForm[MapLayer]):
    """The read-only Bound-layers inline's form.

    ``_post_clean`` — model construction plus ``full_clean()``, i.e.
    ``MapLayer.clean()`` with the whole style stack — is a no-op here:
    nothing on these rows is editable, so there is nothing to validate,
    and an error on a bound row would block the TEMPLATE save from a
    form the curator cannot edit. The template's own ``clean()``
    validates every bound row against the document about to be saved
    and names the row (design D9); stale binding keys are pruned after
    the save (:meth:`MapStyleTemplateAdmin.save_related`).
    """

    # No ``@override``: django-stubs declares no ``_post_clean`` on the
    # ModelForm it types (same gap as ``_update_errors`` below); at
    # runtime this replaces ``BaseModelForm._post_clean``.
    def _post_clean(self) -> None:
        return None


class BoundLayerInline(admin.TabularInline[MapLayer, MapStyleTemplate]):
    """The layers binding a template — read-only, one line each, with a
    change link (design D11: "a read-only list of the bound layers with
    links"). As an Unfold tab it also gives the template change form the
    top-level tab navigation the live editor's tab promotion builds on
    (Unfold renders that navigation only when a form has inline tabs).

    Its forms never run ``MapLayer.clean()`` (:class:`_BoundLayerForm`).
    """

    model = MapLayer
    fk_name = "style_template"
    tab = True
    verbose_name = _("Bound layer")
    verbose_name_plural = _("Bound layers")
    fields = (
        "slug",
        "spec",
        "profile",
        "role",
        "is_active",
        "min_zoom",
        "style_source",
    )
    readonly_fields = fields
    extra = 0
    max_num = 0
    can_delete = False
    show_change_link = True
    show_title = True  # Unfold: the per-row title line carrying the change link
    ordering = ("role", "order", "slug", "spec", "profile")

    @override
    def get_formset(
        self, request: HttpRequest, obj: MapStyleTemplate | None = None, **kwargs: Any
    ) -> Any:
        kwargs["form"] = _BoundLayerForm
        return super().get_formset(request, obj, **kwargs)

    @admin.display(description=_("Style source"))
    def style_source(self, obj: MapLayer) -> str:
        return _style_source_label(obj)


@admin.register(MapStyleTemplate)
class MapStyleTemplateAdmin(ModelAdmin[MapStyleTemplate]):
    """Style templates: the shared document, its binding schema, the
    bound layers (inline tab) and the live editor (design D11)."""

    inlines = (BoundLayerInline,)

    list_display = (
        "slug",
        "profile",
        "name",
        "version",
        "bound_count",
        "seed_state_display",
        "modified",
    )
    list_filter = ("profile",)
    search_fields = ("slug", "name", "description")
    readonly_fields = ("seed_state_display",)
    fieldsets = (
        (
            _("General"),
            {
                "classes": ["tab"],
                "fields": (
                    "slug",
                    "profile",
                    "name",
                    "description",
                    "version",
                    "styl_ignored_rules",
                    "seed_state_display",
                ),
            },
        ),
        (
            _("Document"),
            {
                "classes": ["tab"],
                "fields": ("document", "bindings_schema"),
                "description": _(
                    "The template carries {{layer.<key>}} binding tokens "
                    "(per-row values, declared in bindings_schema), "
                    "{{param}} parameter tokens and {{env:NAME}} tokens. "
                    "The Editor tab previews it bound for a chosen layer; "
                    "the layers binding it have their own tab."
                ),
            },
        ),
    )

    @display(description=_("Bound layers"))
    def bound_count(self, obj: MapStyleTemplate) -> int:
        return obj.bound_layers.count()

    @display(description=_("Seed state"))
    def seed_state_display(self, obj: MapStyleTemplate) -> str:
        """The derived ownership state towards ``map_seed`` (D7): never
        seeded / seeded (equal to the last seed's document and schema) /
        customized (edited since — the seed leaves the whole row
        untouched)."""
        return _seed_state_label(obj.seed_state())

    @override
    def save_related(
        self,
        request: HttpRequest,
        form: ModelForm[MapStyleTemplate],
        formsets: list[Any],
        change: bool,
    ) -> None:
        """Save the related rows, then prune stale binding keys (D9).

        A template save that stops referencing a key leaves that key on
        every bound row — stale. ``clean()`` treats it as prunable, never
        as a rejection, so THIS is where it goes: the keys are deleted
        from the rows (each row saved, its tokens rotate) and one
        warning names the keys, the rows and the template. A required
        rename is still a rejected save (``clean()``) — nothing here can
        turn a rejection into a half-applied edit."""
        super().save_related(request, form, formsets, change)
        template = form.instance
        pruned = template.prune_stale_bindings()
        if pruned:
            keys = sorted({key for _layer, key in pruned})
            layers = {layer.pk for layer, _key in pruned}
            self.message_user(
                request,
                gettext(
                    "Pruned stale binding key(s) %(keys)s from %(count)d layer(s) "
                    "bound to %(template)s — no longer referenced by the "
                    "document."
                )
                % {
                    "keys": ", ".join(keys),
                    "count": len(layers),
                    "template": template,
                },
                messages.WARNING,
            )

    @override
    def get_urls(self) -> list[URLPattern]:
        urls = super().get_urls()
        custom = [
            path(
                "preview-live/",
                self.admin_site.admin_view(self.preview_live_view),
                name="basemaps_mapstyletemplate_preview_live",
            ),
        ]
        return custom + urls

    def preview_live_view(self, request: HttpRequest) -> HttpResponse:
        """Live template preview: bind → lint the bound document →
        resolve → compose (admin widget)."""
        from server.apps.basemaps.preview import preview_live

        return preview_live(request)

    @override
    def change_view(
        self,
        request: HttpRequest,
        object_id: str,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """Pass the pretty-printed documents and the editor config to
        the template (fast load; one shared editor JS)."""
        extra_context = extra_context or {}
        obj = self.get_object(request, object_id)
        if obj is not None:
            extra_context["wd_pretty_document"] = _pretty(obj.document)
            extra_context["wd_pretty_schema"] = _pretty(obj.bindings_schema)
        # the "Preview as" picker (empty on the add form)
        extra_context["wd_bound_layers"] = (
            list(obj.bound_layers.order_by("role", "order", "slug", "spec", "profile"))
            if obj is not None
            else []
        )
        extra_context["wd_editor"] = _editor_config(
            "template",
            preview_url=reverse("admin:basemaps_mapstyletemplate_preview_live"),
            export_name=f"{obj.slug}--{obj.profile}" if obj is not None else "template",
            profile=obj.profile if obj is not None else "",
            slug=obj.slug if obj is not None else "",
            object_id=obj.pk if obj is not None else None,
            initial_zoom=_editor_zoom(None),
            promote=[
                {
                    "field": "id_document",
                    "tab": "document",
                    "label": gettext("Document"),
                }
            ],
            editor_after="document",
            editor_label=_PROMOTE_LABEL,
        )
        return super().change_view(request, object_id, form_url, extra_context)

    @override
    def delete_view(
        self,
        request: HttpRequest,
        object_id: str,
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """Refuse to delete a referenced template readably (design D11).

        The FK is PROTECT: Django's delete view would neither delete nor
        explain (it re-renders the confirmation when protected objects
        exist, and raises on a race) — answer the confirm POST with an
        error message naming the bound layers instead, back on the
        change page."""
        if request.method == "POST":
            template = self.get_object(request, object_id)
            # the permission first: a user who may not delete the template
            # gets Django's 403 from the view below — not the names of the
            # layers bound to it
            if template is not None and self.has_delete_permission(request, template):
                bound = sorted(str(layer) for layer in template.bound_layers.all())
                if bound:
                    self.message_user(
                        request,
                        gettext(
                            "%(template)s is still bound by %(count)s layer(s) and "
                            "was not deleted — detach them first: %(layers)s."
                        )
                        % {
                            "template": template,
                            "count": len(bound),
                            "layers": ", ".join(bound),
                        },
                        messages.ERROR,
                    )
                    return HttpResponseRedirect(
                        reverse(
                            "admin:basemaps_mapstyletemplate_change", args=[template.pk]
                        )
                    )
        try:
            return super().delete_view(request, object_id, extra_context)
        except ProtectedError as exc:
            template = self.get_object(request, object_id)
            layers = sorted(str(layer) for layer in exc.protected_objects)
            self.message_user(
                request,
                gettext(
                    "%(template)s is still bound by %(count)s layer(s) and was not "
                    "deleted — detach them first: %(layers)s."
                )
                % {
                    "template": template if template is not None else object_id,
                    "count": len(layers),
                    "layers": ", ".join(layers),
                },
                messages.ERROR,
            )
            return HttpResponseRedirect(
                reverse("admin:basemaps_mapstyletemplate_change", args=[object_id])
            )


@admin.register(MapLayer)
class MapLayerAdmin(ModelAdmin[MapLayer]):
    """Layer curation: variants, styles, parameters, links, preview."""

    actions = ("detach_from_template",)
    list_display = (
        "slug",
        "spec",
        "profile",
        "role",
        "order",
        "show",
        "is_active",
        "is_default",
        "style_kind",
        "style_source",
        "seed_state_display",
        "slot",
    )
    list_filter = ("role", "spec", "profile", "is_active", "show", "slot")
    list_editable = ("order",)
    search_fields = ("slug", "name", "description")
    autocomplete_fields = (
        "icon",
        "slot",
        "coverage",
        "fallback",
        "license",
        "style_template",
    )
    inlines = (
        MapLayerParameterInline,
        MapLayerCategoryInline,
        MapLayerAttributionInline,
    )
    readonly_fields = (
        "style_serving_url",
        "bound_document_pretty",
        "template_link",
        "seed_state_display",
    )
    fieldsets = (
        (
            _("General"),
            {
                "classes": ["tab"],
                "fields": (
                    "slug",
                    "spec",
                    "profile",
                    "version",
                    "role",
                    "name",
                    "description",
                    "icon",
                    "icon_badge",
                    "slot",
                    "order",
                    "show",
                    "is_active",
                    "is_default",
                    "seed_state_display",
                ),
            },
        ),
        (
            _("Style"),
            {
                "classes": ["tab"],
                "fields": (
                    "style",
                    "style_url",
                    "styl_ignored_rules",
                    "min_zoom",
                    "max_zoom",
                    "style_serving_url",
                ),
            },
        ),
        (
            _("Config"),
            {
                "classes": ["tab"],
                "fields": (
                    "coverage",
                    "fallback_min_zoom",
                    "fallback",
                    "anchors",
                    "config",
                    "interaction",
                    "preview_url",
                    "license",
                ),
            },
        ),
    )
    #: The bound-row fieldsets (D11): no inline style editor, no
    #: ``style_url``/``version``/``styl_ignored_rules`` (the template owns
    #: the document) — the template reference, the bindings (the
    #: built-ins ``min_zoom``/``max_zoom`` among them) and the bound
    #: document read-only.
    bound_fieldsets: _FieldsetSpec = (
        (
            _("General"),
            {
                "classes": ["tab"],
                "fields": (
                    "slug",
                    "spec",
                    "profile",
                    "role",
                    "name",
                    "description",
                    "icon",
                    "icon_badge",
                    "slot",
                    "order",
                    "show",
                    "is_active",
                    "is_default",
                    "seed_state_display",
                ),
            },
        ),
        (
            _("Template"),
            {
                "classes": ["tab"],
                "fields": (
                    "style_template",
                    "template_link",
                    "min_zoom",
                    "max_zoom",
                    "style_bindings",
                    "bound_document_pretty",
                    "style_serving_url",
                ),
                "description": _(
                    "This row binds a style template: its document is the "
                    "template bound to these values. {{layer.slug}}, "
                    "{{layer.min_zoom}} and {{layer.max_zoom}} are the row's "
                    "built-ins; every other key is a binding below. The "
                    "inline style editor is not offered — detach to edit a "
                    "copy of your own."
                ),
            },
        ),
        (
            _("Config"),
            {
                "classes": ["tab"],
                "fields": (
                    "coverage",
                    "fallback_min_zoom",
                    "fallback",
                    "anchors",
                    "config",
                    "interaction",
                    "preview_url",
                    "license",
                ),
            },
        ),
    )

    @override
    def get_fieldsets(
        self, request: HttpRequest, obj: MapLayer | None = None
    ) -> _FieldsetSpec:
        """Bound rows get the template fieldsets; the add form offers the
        three-way style source (a new row may be created bound to a
        template); inline rows are unchanged."""
        if obj is not None and obj.is_bound:
            return list(self.bound_fieldsets)
        fieldsets: list[tuple[_StrOrPromise | None, _FieldOpts]] = list(
            self.fieldsets or ()
        )
        if obj is None:
            extended: list[tuple[_StrOrPromise | None, _FieldOpts]] = []
            for label, options in fieldsets:
                fields = options["fields"]
                updated: _FieldOpts = {
                    "fields": (
                        (*fields, "style_template", "style_bindings")
                        if "style" in fields
                        else fields
                    )
                }
                if "classes" in options:
                    updated["classes"] = options["classes"]
                if "description" in options:
                    updated["description"] = options["description"]
                extended.append((label, updated))
            fieldsets = extended
        return fieldsets

    @display(description=_("Style"), boolean=True)
    def style_kind(self, obj: MapLayer) -> bool:
        """The layer serves a document of ours — inline or bound (the
        effective document; external rows serve a URL only)."""
        return obj.style is not None or obj.is_bound

    @display(description=_("Style source"), empty_value="—")
    def style_source(self, obj: MapLayer) -> str:
        """inline / template / external — who owns the document."""
        return _style_source_label(obj)

    @display(description=_("Seed state"))
    def seed_state_display(self, obj: MapLayer) -> str:
        """The layer row's derived ownership state towards ``map_seed``
        (D7) — on inline, bound and new rows alike: never seeded (not a
        seed row, or a database from before the fingerprints), seeded
        (its style content equals the last seed's), customized (its
        inline style or bindings were edited since — the seed leaves
        them untouched). The same label as on the template rows.
        """
        return _seed_state_label(obj.seed_state())

    @admin.display(description=_("Bound document"))
    def bound_document_pretty(self, obj: MapLayer) -> str:
        """The bound document as served, read-only — the live editor
        refreshes it from every preview response; a collapsed fallback
        for a page without JavaScript."""
        if not obj.is_bound:
            return "—"
        try:
            document = obj.effective_style()
        except binding.BindingError as exc:
            return format_html(
                '<p class="wd-g-error">{}</p>',
                gettext("Cannot be bound: %(reason)s") % {"reason": str(exc)},
            )
        return format_html(
            "<details><summary>{}</summary>"
            '<pre id="wd-bound-fallback" class="wd-bound-doc">{}</pre></details>',
            gettext("Bound document (as served)"),
            _pretty(document),
        )

    @admin.display(description=_("Template"))
    def template_link(self, obj: MapLayer) -> str:
        """A link to the bound template's change page."""
        template = obj.style_template
        if template is None:
            return "—"
        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:basemaps_mapstyletemplate_change", args=[template.pk]),
            template.__str__(),
        )

    @override
    def get_form(
        self,
        request: HttpRequest,
        obj: MapLayer | None = None,
        change: bool = False,
        **kwargs: Any,
    ) -> type[ModelForm[MapLayer]]:
        """A bound row's form has no ``style`` field (no inline editor), but
        ``MapLayer.clean()`` reports binding and bound-document problems
        under that key — and Django's ``ErrorDict`` rejects keys that are
        not form fields. Move them to ``style_bindings``, the row's one
        editing surface, before the form's errors are collected."""
        form_class = super().get_form(request, obj, change, **kwargs)
        if obj is None or not obj.is_bound or "style" in form_class.base_fields:
            return form_class

        def _update_errors(self: ModelForm[MapLayer], errors: ValidationError) -> None:
            error_dict = getattr(errors, "error_dict", None)
            if isinstance(error_dict, dict) and "style" in error_dict:
                moved = error_dict.pop("style")
                error_dict["style_bindings"] = [
                    *(error_dict.get("style_bindings") or []),
                    *moved,
                ]
            # the generated ModelForm's own handling — the dynamic subclass
            # would otherwise recurse into this override
            super(type(self), self)._update_errors(errors)  # type: ignore  # django-stubs declares no _update_errors on the generated ModelForm

        return type(
            form_class.__name__, (form_class,), {"_update_errors": _update_errors}
        )

    @override
    def get_urls(self) -> list[URLPattern]:
        urls = super().get_urls()
        custom = [
            path(
                "<path:object_id>/preview/",
                self.admin_site.admin_view(self.preview_view),
                name="basemaps_maplayer_preview",
            ),
            path(
                "<path:object_id>/detach/",
                self.admin_site.admin_view(self.detach_view),
                name="basemaps_maplayer_detach",
            ),
            path(
                "preview-live/",
                self.admin_site.admin_view(self.preview_live_view),
                name="basemaps_maplayer_preview_live",
            ),
        ]
        return custom + urls

    def preview_view(self, request: HttpRequest, object_id: str) -> HttpResponse:
        """Live MapLibre preview of the layer's resolved style."""
        layer = get_object_or_404(
            MapLayer.objects.select_related("style_template"), pk=object_id
        )
        style_url = ""
        if layer.style is not None or layer.is_bound:
            style_url = style_endpoint_url(layer.slug, layer.spec)
        context = {
            **self.admin_site.each_context(request),
            "layer": layer,
            "style_url": style_url,
            "external_style_url": layer.style_url or "",
            "title": _("Preview: %(layer)s") % {"layer": layer.slug},
        }
        return render(request, "admin/basemaps/maplayer/preview.html", context)

    def detach_view(self, request: HttpRequest, object_id: str) -> HttpResponse:
        """POST: detach one bound row from its template — the change
        form's button posts here with fetch (a nested form is invalid
        HTML), then reloads the page as an inline row."""
        layer = self.get_object(request, object_id)
        if layer is None:
            return HttpResponseRedirect(reverse("admin:basemaps_maplayer_changelist"))
        if not self.has_change_permission(request, layer):
            raise PermissionDenied
        change_url = reverse("admin:basemaps_maplayer_change", args=[layer.pk])
        if request.method != "POST":
            return HttpResponseRedirect(change_url)
        if not layer.is_bound:
            self.message_user(
                request,
                gettext("%(layer)s binds no style template.") % {"layer": layer},
                messages.WARNING,
            )
            return HttpResponseRedirect(change_url)
        try:
            detach_layer(layer)
        except binding.BindingError as exc:
            self.message_user(
                request,
                gettext("%(layer)s was not detached: %(reason)s")
                % {"layer": layer, "reason": str(exc)},
                messages.ERROR,
            )
            return HttpResponseRedirect(change_url)
        self.message_user(
            request,
            gettext("%(layer)s now owns an inline copy of its bound document.")
            % {"layer": layer},
            messages.SUCCESS,
        )
        return HttpResponseRedirect(change_url)

    def preview_live_view(self, request: HttpRequest) -> HttpResponse:
        """Live style preview: resolve + lint + compose (admin widget)."""
        from server.apps.basemaps.preview import preview_live

        return preview_live(request)

    # ``permissions=["change"]``: Django keeps an action without
    # ``allowed_permissions`` for every user who can open the changelist —
    # view-only staff included (the detach view checks the same permission)
    @admin.action(
        description=_("Detach selected layers from their template"),
        permissions=["change"],
    )
    def detach_from_template(
        self, request: HttpRequest, queryset: QuerySet[MapLayer]
    ) -> None:
        """Changelist action: every selected bound row gets its bound
        document as its own inline style (D4); inline rows are skipped."""
        detached = 0
        skipped = 0
        for layer in queryset.select_related("style_template"):
            if not layer.is_bound:
                skipped += 1
                continue
            try:
                detach_layer(layer)
            except binding.BindingError as exc:
                self.message_user(
                    request,
                    gettext("%(layer)s was not detached: %(reason)s")
                    % {"layer": layer, "reason": str(exc)},
                    messages.ERROR,
                )
                continue
            detached += 1
        if detached:
            self.message_user(
                request,
                gettext("%(count)d layer(s) detached from their template.")
                % {"count": detached},
                messages.SUCCESS,
            )
        if skipped:
            self.message_user(
                request,
                gettext("%(count)d inline layer(s) skipped (not template-bound).")
                % {"count": skipped},
                messages.INFO,
            )

    @override
    def change_view(
        self,
        request: HttpRequest,
        object_id: str,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """Pass the pretty-printed documents and the editor config to
        the template (fast load; one shared editor JS)."""
        extra_context = extra_context or {}
        obj = self.get_object(request, object_id)
        if obj is not None and obj.style is not None:
            extra_context["wd_pretty_style"] = _pretty(obj.style)
        if obj is not None and obj.is_bound and obj.style_template is not None:
            extra_context["wd_pretty_schema"] = _pretty(
                obj.style_template.bindings_schema
            )
        extra_context["wd_editor"] = self._editor_config_for(obj)
        return super().change_view(request, object_id, form_url, extra_context)

    def _editor_config_for(self, obj: MapLayer | None) -> dict[str, Any]:
        common: dict[str, Any] = {
            "preview_url": reverse("admin:basemaps_maplayer_preview_live"),
            "export_name": f"{obj.slug}--{obj.profile}" if obj is not None else "layer",
            "profile": obj.profile if obj is not None else "",
            "slug": obj.slug if obj is not None else "",
            "object_id": obj.pk if obj is not None else None,
            "initial_zoom": _editor_zoom(obj.min_zoom if obj is not None else None),
        }
        promote = [
            {
                "field": "id_style_template"
                if (obj is not None and obj.is_bound)
                else "id_style",
                "tab": "settings",
                "label": gettext("Template")
                if (obj is not None and obj.is_bound)
                else gettext("Settings"),
            },
            {"field": "id_config", "tab": "config", "label": gettext("Config")},
        ]
        if obj is not None and obj.is_bound:
            return _editor_config(
                "bound",
                template_id=obj.style_template_id,
                detach_url=reverse("admin:basemaps_maplayer_detach", args=[obj.pk]),
                promote=promote,
                editor_after="settings",
                editor_label=_PROMOTE_LABEL,
                **common,
            )
        return _editor_config(
            "layer",
            promote=promote,
            editor_after="settings",
            editor_label=_PROMOTE_LABEL,
            **common,
        )

    def style_serving_url(self, obj: MapLayer) -> str:
        """The public style endpoint URL for this layer variant."""
        if not obj.pk:
            return "—"
        if obj.style is not None or obj.is_bound:
            return style_endpoint_url(obj.slug, obj.spec)
        return obj.style_url or "—"

    style_serving_url.short_description = _("Served at")  # type: ignore[attr-defined]


@admin.register(TileAssetVersion)
class TileAssetVersionAdmin(ModelAdmin):
    """Asset version registry — read-only for machine-written rows.

    ``martin_sync`` entries are published by the watcher (observed
    bytes); only ``external`` entries are editable, and only their
    ``version`` (manual bump when a provider changes without validators).
    """

    list_display = ("key", "origin", "version", "last_checked", "modified")
    list_filter = ("origin",)
    search_fields = ("key", "version")
    ordering = ("origin", "key")

    @override
    def get_readonly_fields(
        self, request: HttpRequest, obj: TileAssetVersion | None = None
    ) -> list[str] | tuple[str, ...]:
        base = ("created", "modified", "last_checked")
        if obj is None:
            # Add form: key/origin/version editable (manual external
            # registration); validators stay machine-managed.
            return base + ("etag", "last_modified")
        if obj.origin == TileAssetVersion.Origin.external:
            return base + ("origin", "key", "etag", "last_modified")
        return base + ("origin", "key", "version", "etag", "last_modified")
