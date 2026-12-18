"""Per-object links of a listing organization (``Organization.link_hut_pattern``).

One template renders the link of an organization to "its" object — e.g.
``https://www.alpsonline.org/reservation/calendar?hut_id={{id}}&lang={{lang}}``
— from the association's source id and props, the organization's slug and
config, and a language. Shared by the hut source row (stored per hut) and
the geoplace ``sources[]`` member (rendered per request).
"""

from collections.abc import Mapping
from typing import Any

from jinja2 import Environment

from django.conf import settings
from django.utils.translation import get_language

from server.apps.organizations.models import Organization


def render_link_pattern(
    pattern: str,
    *,
    slug: str,
    source_id: str | None,
    props: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    lang: str | None = None,
) -> str:
    """Render ``pattern`` for one object; empty when there is no pattern."""
    if not pattern:
        return ""
    # pi-lens-ignore: python.flask.security.xss.audit.direct-use-of-jinja2.direct-use-of-jinja2, Semgrep:python.flask.security.xss.audit
    template = Environment().from_string(pattern)
    return template.render(
        lang=lang or get_language() or settings.LANGUAGE_CODE,
        slug=slug,
        id=source_id,
        props=dict(props or {}),
        config=dict(config or {}),
    )


def render_source_link(
    organization: Organization,
    source_id: str | None,
    props: Mapping[str, Any] | None,
    lang: str | None = None,
) -> str:
    """The organization's link to the object behind ``source_id``/``props``."""
    return render_link_pattern(
        organization.link_hut_pattern,
        slug=organization.slug,
        source_id=source_id,
        props=props,
        config=organization.config,
        lang=lang,
    )


#: Stands in for a missing id/props when probing whether a pattern depends
#: on the association at all.
_BLANK_ID = "__wodore_blank__"


def object_link(
    pattern: str,
    *,
    slug: str,
    source_id: str | None,
    props: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    lang: str | None = None,
) -> str | None:
    """The organization's link to one object — or ``None``.

    ``None`` when there is no pattern or no source id, and when the
    rendered URL does not depend on the association's id/props (it comes
    out the same with a blank id and no props): such a pattern is the
    organization's general page, not a link to this object.
    """
    if not pattern or not source_id:
        return None
    rendered = render_link_pattern(
        pattern,
        slug=slug,
        source_id=source_id,
        props=props,
        config=config,
        lang=lang,
    )
    blank = render_link_pattern(
        pattern, slug=slug, source_id=_BLANK_ID, props={}, config=config, lang=lang
    )
    return rendered if rendered != blank else None
