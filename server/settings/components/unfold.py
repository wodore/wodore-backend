"""
This file contains a definition for unfold admin

Read more about it:
https://github.com/unfoldadmin/django-unfold
https://github.com/unfoldadmin/django-unfold#configuration

"""

from typing import TYPE_CHECKING, Any

from django.templatetags.static import static
from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _

if TYPE_CHECKING:
    from django.http import HttpRequest

# The unfold settings dict is a heterogeneous configuration structure
# consumed by the unfold admin template tags (string, bool, dict, list
# and ``Callable[[HttpRequest], ...]`` callbacks). The broad value type
# keeps that contract explicit without narrowing runtime semantics.
UNFOLD: dict[str, Any] = {
    "SITE_TITLE": "wodo.re",
    "SITE_HEADER": "Wodore Admin",
    "SITE_URL": "/",
    # Required by UnfoldAdminJSONSchemaWidget (get_setting_value("FORMS")
    # must resolve to a dict — schema-driven extra editing).
    "FORMS": {},
    "SITE_ICON": lambda request: static(
        "main/images/favicon-32x32.png"
    ),  # both modes, optimise for 32px height
    # "SITE_LOGO": lambda request: static("main/images/favicon-32x32.png"),  # both modes, optimise for 32px height
    # "SITE_ICON": lambda request: static("icon.svg"),  # both modes, optimise for 32px height
    # "SITE_ICON": {
    #    "light": lambda request: static("icon-light.svg"),  # light mode
    #    "dark": lambda request: static("icon-dark.svg"),  # dark mode
    # },
    ## "SITE_LOGO": lambda request: static("logo.svg"),  # both modes, optimise for 32px height
    # "SITE_LOGO": {
    #    "light": lambda request: static("logo-light.svg"),  # light mode
    #    "dark": lambda request: static("logo-dark.svg"),  # dark mode
    # },
    "SITE_SYMBOL": "cottage",  # symbol from icon set
    "SITE_FAVICONS": [
        {
            "rel": "icon",
            "sizes": "16x16",
            "type": "image/png",
            "href": lambda request: static("main/images/favicon-16x16.png"),
        },
        {
            "rel": "icon",
            "sizes": "32x32",
            "type": "image/png",
            "href": lambda request: static("main/images/favicon-32x32.png"),
        },
    ],
    "SHOW_HISTORY": True,  # show/hide "History" button, default: True
    "SHOW_VIEW_ON_SITE": True,  # show/hide "View on site" button, default: True
    "SHOW_LANGUAGES": True,
    "ENVIRONMENT": "server.core.utils.environment_callback",
    # "DASHBOARD_CALLBACK": "sample_app.dashboard_callback",
    # "LOGIN": {
    #    "image": lambda request: static("sample/login-bg.jpg"),
    #    "redirect_after": lambda request: reverse_lazy("admin:APP_MODEL_changelist"),
    # },
    "STYLES": [
        lambda request: static("css/styles.css"),
        lambda request: static("css/dj_map.css"),
    ],
    # "SCRIPTS": [
    #    lambda request: static("js/script.js"),
    # ],
    "COLORS": {
        "primary": {
            # accent
            # "100": "#e8c563",
            # "200": "#e3c04f",
            # "300": "#debd3a",
            # "400": "#d8bb27",
            # "500": "#bfab25",
            # "600": "#ad951f",
            # "700": "#998019",
            # "800": "#846a15",
            # "900": "#6f5610",
            "100": "#8fd6b7",
            "200": "#6dc59f",
            "300": "#4db286",
            "400": "#408c6b",
            "500": "#346751",
            "600": "#2a5b46",
            "700": "#224e3b",
            "800": "#1a4231",
            "900": "#133426",
        },
    },
    # NOTE: EXTENSIONS (modeltranslation flags) was removed in django-unfold
    # 0.102 (PR #2181): the setting is silently ignored since then and
    # translated field labels render their default "[en]"-style suffixes.
    "SIDEBAR": {
        "show_search": False,  # Search in applications and models names
        "show_all_applications": True,  # Dropdown with all applications and models
        "navigation": [
            {
                # "title": _("Navigation"),
                "separator": False,  # Top border
                "items": [
                    {
                        "title": _("Dashboard"),
                        "icon": "dashboard",  # Supported icon set: https://fonts.google.com/icons
                        "link": reverse_lazy("admin:index"),
                        # "badge": "sample_app.badge_callback",
                        "permission": lambda request: request.user.is_superuser,
                        # "permission": lambda request: request.user.has_perm("huts.view_hut"),
                    },
                ],
            },
            {
                "title": None,  # _("App"),
                "separator": True,  # Top border
                "items": [
                    {
                        "title": _("Huts"),
                        "icon": "house",
                        "link": reverse_lazy("admin:huts_hut_changelist"),
                        "permission": lambda request: request.user.has_perm(
                            "huts.view_hut"
                        ),
                    },
                    {
                        "title": _("Availability"),
                        "icon": "event_available",
                        "link": reverse_lazy(
                            "admin:availability_hutavailability_changelist"
                        ),
                        "permission": lambda request: request.user.has_perm(
                            "availability.view_hutavailability"
                        ),
                    },
                    {
                        "title": _("Owners"),
                        "icon": "location_away",
                        "link": reverse_lazy("admin:owners_owner_changelist"),
                        "permission": lambda request: request.user.has_perm(
                            "owners.view_owner"
                        ),
                    },
                    {
                        "title": _("Parties"),
                        "icon": "groups",
                        "link": reverse_lazy("admin:parties_party_changelist"),
                        "permission": lambda request: request.user.has_perm(
                            "parties.view_party"
                        ),
                    },
                    {
                        "title": _("Organizations"),
                        "icon": "corporate_fare",
                        "link": reverse_lazy(
                            "admin:organizations_organization_changelist"
                        ),
                        "permission": lambda request: request.user.has_perm(
                            "organizations.view_organization"
                        ),
                    },
                    {
                        "title": _("Categories"),
                        "icon": "category",
                        "link": reverse_lazy("admin:categories_category_changelist"),
                        "permission": lambda request: request.user.has_perm(
                            "categories.view_category"
                        ),
                    },
                    {
                        "title": _("Icons"),
                        "icon": "interests",
                        "link": reverse_lazy("admin:symbols_icon_changelist"),
                        "permission": lambda request: request.user.has_perm(
                            "symbols.view_icon"
                        ),
                    },
                    {
                        "title": _("Contacts"),
                        "icon": "contacts",
                        "link": reverse_lazy("admin:contacts_contact_changelist"),
                        "permission": lambda request: request.user.has_perm(
                            "contacts.change_contact"
                        ),
                    },
                    {
                        "title": _("Meteo"),
                        "icon": "wb_sunny",
                        "link": reverse_lazy("admin:meteo_weathercode_changelist"),
                        "permission": lambda request: request.user.has_perm(
                            "meteo.view_weathercode"
                        ),
                    },
                ],
            },
            {
                "title": None,  # lambda request: _("Users") if request.user.is_superuser else None,  # TODO: does not work
                "separator": True,  # Top border
                "items": [
                    {
                        "title": _("Geo Places"),
                        "icon": "map_search",
                        "link": reverse_lazy("admin:geometries_geoplace_changelist"),
                        "permission": lambda request: request.user.has_perm(
                            "geometries_geoplace.view_feature"
                        ),
                    },
                    {
                        "title": _("Tile Map"),
                        "icon": "map",
                        "link": reverse_lazy("admin:geometries_geoplace_tilemap"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": _("External Links"),
                        "icon": "link",
                        "link": reverse_lazy(
                            "admin:external_links_externallink_changelist"
                        ),
                        "permission": lambda request: request.user.has_perm(
                            "external_links.view_externallink"
                        ),
                    },
                    {
                        "title": _("External"),
                        "icon": "public",
                        "link": reverse_lazy(
                            "admin:external_geonames_feature_changelist"
                        ),
                        "permission": lambda request: request.user.has_perm(
                            "external_geonames.view_feature"
                        ),
                    },
                ],
            },
            {
                "title": None,  # lambda request: _("Users") if request.user.is_superuser else None,  # TODO: does not work
                "separator": True,  # Top border
                "items": [
                    {
                        "title": _("Feedbacks"),
                        "icon": "feedback",
                        "link": reverse_lazy("admin:feedbacks_feedback_changelist"),
                        "permission": lambda request: request.user.has_perm(
                            "feedbacks.change_feedback"
                        ),
                    },
                    {
                        "title": _("Images"),
                        "icon": "photo_library",
                        "link": reverse_lazy("admin:images_image_changelist"),
                        "permission": lambda request: request.user.has_perm(
                            "images.change_image"
                        ),
                    },
                    {
                        "title": _("Symbols"),
                        "icon": "star",
                        "link": reverse_lazy("admin:symbols_symbol_changelist"),
                        "permission": lambda request: request.user.has_perm(
                            "symbols.view_symbol"
                        ),
                    },
                    {
                        "title": _("Licenses"),
                        "icon": "copyright",
                        "link": reverse_lazy("admin:licenses_license_changelist"),
                        "permission": lambda request: request.user.has_perm(
                            "licenses.change_feedback"
                        ),
                    },
                ],
            },
            {
                "title": None,  # lambda request: _("Users") if request.user.is_superuser else None,  # TODO: does not work
                "separator": True,  # Top border
                "items": [
                    {
                        "title": _("Zitadel Users"),
                        "icon": "manage_accounts",
                        "link": "https://auth.burginfra.com/ui/console/users",
                        "permission": lambda request: request.user.is_superuser,
                        "target": "_blank",
                    },
                    {
                        "title": _("Groups"),
                        "icon": "groups",
                        "link": reverse_lazy("admin:auth_group_changelist"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": _("Users"),
                        "icon": "person",
                        "link": reverse_lazy("admin:accounts_user_changelist"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                ],
            },
            {
                "title": _("External Links"),
                "separator": True,  # Top border
                "items": [
                    {
                        "title": _("API"),
                        "badge": "v1",
                        "icon": "api",
                        "link": "/v1/docs",
                        "permission": lambda request: request.user.is_superuser,
                        "target": "_blank",
                    },
                    {
                        "title": _("Frontend (wodo.re)"),
                        "icon": "captive_portal",
                        "link": "https://wodo.re",
                        "target": "_blank",
                    },
                ],
            },
            {
                "title": _("Command Runner"),
                "separator": True,
                "collapsible": True,
                "items": [
                    {
                        "title": _("Commands"),
                        "icon": "terminal",
                        "link": reverse_lazy(
                            "admin:django_admin_runner_registeredcommand_changelist"
                        ),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": _("Results"),
                        "icon": "history",
                        "link": reverse_lazy(
                            "admin:django_admin_runner_commandexecution_changelist"
                        ),
                        "permission": lambda request: request.user.is_superuser,
                    },
                ],
            },
            {
                "title": _("Scheduled Tasks"),
                "separator": False,
                "collapsible": True,
                "items": [
                    {
                        "title": _("Schedules"),
                        "icon": "schedule",
                        "link": reverse_lazy("admin:django_q_schedule_changelist"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": _("Successful tasks"),
                        "icon": "check_circle",
                        "link": reverse_lazy("admin:django_q_success_changelist"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": _("Failed tasks"),
                        "icon": "error",
                        "link": reverse_lazy("admin:django_q_failure_changelist"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": _("Queued tasks"),
                        "icon": "list_alt",
                        "link": reverse_lazy("admin:django_q_ormq_changelist"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                ],
            },
        ],
    },
    "TABS": [
        {
            "models": [
                "basemaps.maplayer",
                "basemaps.mapstyletemplate",
                "basemaps.mapparameter",
                "basemaps.mapcoverage",
                "basemaps.mapslot",
                "basemaps.maplegend",
            ],
            "items": [
                {
                    "title": _("Map layers"),
                    "link": reverse_lazy("admin:basemaps_maplayer_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "basemaps.view_maplayer"
                    ),
                },
                {
                    "title": _("Style templates"),
                    "link": reverse_lazy("admin:basemaps_mapstyletemplate_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "basemaps.view_mapstyletemplate"
                    ),
                },
                {
                    "title": _("Parameters"),
                    "link": reverse_lazy("admin:basemaps_mapparameter_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "basemaps.view_mapparameter"
                    ),
                },
                {
                    "title": _("Coverages"),
                    "link": reverse_lazy("admin:basemaps_mapcoverage_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "basemaps.view_mapcoverage"
                    ),
                },
                {
                    "title": _("Legends"),
                    "link": reverse_lazy("admin:basemaps_maplegend_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "basemaps.view_maplegend"
                    ),
                },
            ],
        },
        {
            "models": [
                "huts.hut",
                "huts.hutsource",
                "reviews.submittedreview",
                "reviews.reviewblacklist",
                "reviews.reviewmergerequest",
                "reviews.hutreviewsubject",
            ],
            "items": [
                {
                    "title": _("Huts"),
                    "link": reverse_lazy("admin:huts_hut_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "huts.view_hut"
                    ),
                },
                {
                    "title": _("Sources"),
                    "link": reverse_lazy("admin:huts_hutsource_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "huts.view_hutsource"
                    ),
                },
            ],
        },
        {
            "models": [
                "availability.hutavailability",
                "availability.hutavailabilityhistory",
                "availability.availabilitystatus",
            ],
            "items": [
                {
                    "title": _("Availability"),
                    "link": reverse_lazy(
                        "admin:availability_hutavailability_changelist"
                    ),
                    "permission": lambda request: request.user.has_perm(
                        "availability.view_hutavailability"
                    ),
                },
                {
                    "title": _("History"),
                    "link": reverse_lazy(
                        "admin:availability_hutavailabilityhistory_changelist"
                    ),
                    "permission": lambda request: request.user.has_perm(
                        "availability.view_hutavailabilityhistory"
                    ),
                },
                {
                    "title": _("Status"),
                    "link": reverse_lazy(
                        "admin:availability_availabilitystatus_changelist"
                    ),
                    "permission": lambda request: request.user.has_perm(
                        "availability.view_availabilitystatus"
                    ),
                },
            ],
        },
        {
            "models": [
                "contacts.contact",
                "contacts.contactfunction",
            ],
            "items": [
                {
                    "title": _("Contacts"),
                    "link": reverse_lazy("admin:contacts_contact_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "contacts.view_contacts"
                    ),
                },
                {
                    "title": _("Contact Functions"),
                    "link": reverse_lazy("admin:contacts_contactfunction_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "contacts.view_contactfunctions"
                    ),
                },
            ],
        },
        {
            "models": [
                "owners.owner",
                "owners.ownercontactassociation",
                "owners.ownerhutproxy",
            ],
            "items": [
                {
                    "title": _("Owners"),
                    "link": reverse_lazy("admin:owners_owner_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "owners.view_owner"
                    ),
                },
                {
                    "title": _("with Contacts"),
                    "link": reverse_lazy(
                        "admin:owners_ownercontactassociation_changelist"
                    ),
                    "permission": lambda request: request.user.has_perm(
                        "owners.view_ownercontactassociation"
                    ),
                },
                {
                    "title": _("with Huts"),
                    "link": reverse_lazy("admin:owners_ownerhutproxy_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "owners.view_ownerhutproxy"
                    ),
                },
            ],
        },
        {
            "models": [
                "parties.party",
                "parties.partylink",
            ],
            "items": [
                {
                    "title": _("Parties"),
                    "link": reverse_lazy("admin:parties_party_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "parties.view_party"
                    ),
                },
                {
                    "title": _("Party Links"),
                    "link": reverse_lazy("admin:parties_partylink_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "parties.view_partylink"
                    ),
                },
            ],
        },
        {
            "models": [
                "images.image",
                "images.imagetag",
            ],
            "items": [
                {
                    "title": _("Images"),
                    "link": reverse_lazy("admin:images_image_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "images.view_images"
                    ),
                },
                {
                    "title": _("Image Tags"),
                    "link": reverse_lazy("admin:images_imagetag_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "images.view_imagetags"
                    ),
                },
            ],
        },
        {
            "models": [
                "symbols.symbol",
            ],
            "items": [
                {
                    "title": _("Symbols"),
                    "link": reverse_lazy("admin:symbols_symbol_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "symbols.view_symbol"
                    ),
                },
            ],
        },
        {
            "models": [
                "external_geonames.feature",
                "external_geonames.geoname",
                "external_geonames.alternativename",
                "external_geonames.boundary",
            ],
            "items": [
                {
                    "title": _("Features"),
                    "link": reverse_lazy("admin:external_geonames_feature_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "external_geonames.view_feature"
                    ),
                },
                {
                    "title": _("GeoNames"),
                    "link": reverse_lazy("admin:external_geonames_geoname_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "external_geonames.view_geoname"
                    ),
                },
                {
                    "title": _("Alternative Names"),
                    "link": reverse_lazy(
                        "admin:external_geonames_alternativename_changelist"
                    ),
                    "permission": lambda request: request.user.has_perm(
                        "external_geonames.view_alternativename"
                    ),
                },
                {
                    "title": _("Boundaries"),
                    "link": reverse_lazy("admin:external_geonames_boundary_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "external_geonames.view_boundary"
                    ),
                },
            ],
        },
        {
            "models": [
                "geometries.geoplace",
                "geometries.amenitydetail",
            ],
            "items": [
                {
                    "title": _("Geo Places"),
                    "link": reverse_lazy("admin:geometries_geoplace_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "geometries.view_geoplace"
                    ),
                },
                {
                    "title": _("Amenities"),
                    "link": reverse_lazy("admin:geometries_amenitydetail_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "geometries.view_amenitydetail"
                    ),
                },
            ],
        },
        {
            "models": [
                "meteo.weathercode",
                "meteo.weathercodesymbolcollection",
                "meteo.weathercodesymbol",
            ],
            "items": [
                {
                    "title": _("Weather Codes"),
                    "link": reverse_lazy("admin:meteo_weathercode_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "meteo.view_weathercode"
                    ),
                },
                {
                    "title": _("Symbol Collections"),
                    "link": reverse_lazy(
                        "admin:meteo_weathercodesymbolcollection_changelist"
                    ),
                    "permission": lambda request: request.user.has_perm(
                        "meteo.view_weathercodesymbolcollection"
                    ),
                },
                {
                    "title": _("Code Symbols"),
                    "link": reverse_lazy("admin:meteo_weathercodesymbol_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "meteo.view_weathercodesymbol"
                    ),
                },
            ],
        },
        {
            "models": [
                "envvars.envvar",
            ],
            "items": [
                {
                    "title": _("Environment Variables"),
                    "link": reverse_lazy("admin:envvars_envvar_changelist"),
                    "permission": lambda request: request.user.has_perm(
                        "envvars.view_envvar"
                    ),
                },
            ],
        },
    ],
}


def dashboard_callback(
    request: "HttpRequest", context: dict[str, Any]
) -> dict[str, Any]:
    """
    Callback to prepare custom variables for index template which is used as dashboard
    template. It can be overridden in application by creating custom admin/index.html.
    """
    context.update(
        {
            "sample": "example",  # this will be injected into templates/admin/index.html
        }
    )
    return context


def badge_callback(request: "HttpRequest") -> int:
    return 3


def permission_callback(request: "HttpRequest") -> bool:
    return request.user.has_perm(  # type: ignore  # dynamic attr: plugin-less inference gap
        "sample_app.change_model"
    )
