"""Per-object links of a listing organization (``Organization.link_hut_pattern``).

One template renders the link of an organization to "its" object — e.g.
``https://www.alpsonline.org/reservation/calendar?hut_id={{id}}&lang={{lang}}``
— from the association's source id and props, the organization's slug and
config, and a language. Shared by the hut source row (stored per hut) and
the geoplace ``sources[]`` member (rendered per request).
"""

import json
import logging
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from jinja2 import Template, TemplateError
from jinja2.sandbox import SandboxedEnvironment

from django.conf import settings
from django.utils.translation import get_language

from server.apps.organizations.models import Organization

logger = logging.getLogger(__name__)

#: One environment for every pattern — org-admin configured, hence sandboxed.
_ENV = SandboxedEnvironment()

#: Stands in for a missing id/props when probing whether a pattern depends
#: on the association at all.
_BLANK_ID = "__wodore_blank__"

_warned: set[str] = set()


@lru_cache(maxsize=256)
def _template(pattern: str) -> Template:
    # pi-lens-ignore: python.flask.security.xss.audit.direct-use-of-jinja2.direct-use-of-jinja2, Semgrep:python.flask.security.xss.audit.direct-use-of-jinja2.direct-use-of-jinja2 -- deliberate: renders org-admin-configured link_hut_pattern templates (Django, not Flask; pattern source is admin-controlled)
    return _ENV.from_string(pattern)


def _as_mapping(value: Any) -> Mapping[str, Any]:
    """JSON columns may hold any JSON — only an object is a template context."""
    return value if isinstance(value, Mapping) else {}


def render_link_pattern(
    pattern: str,
    *,
    slug: str,
    source_id: str | None,
    props: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    lang: str | None = None,
) -> str:
    """Render ``pattern`` for one object; empty when there is no pattern.

    Raises ``TemplateError`` for a broken pattern or config — the hut
    source row wants that (a bad pattern must not be stored);
    ``object_link`` turns it into "no link" for API reads.
    """
    if not pattern:
        return ""
    return _template(pattern).render(
        lang=lang or get_language() or settings.LANGUAGE_CODE,
        slug=slug,
        id=source_id,
        props=dict(_as_mapping(props)),
        config=dict(_as_mapping(config)),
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


@lru_cache(maxsize=1024)
def _blank_render(pattern: str, slug: str, config_json: str, lang: str) -> str | None:
    """The pattern rendered with a blank id and no props (cached)."""
    try:
        return render_link_pattern(
            pattern,
            slug=slug,
            source_id=_BLANK_ID,
            props={},
            config=json.loads(config_json),
            lang=lang,
        )
    except (TemplateError, TypeError, ValueError):
        return None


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

    ``None`` when there is no pattern or no source id, when the pattern
    cannot be rendered (broken pattern or config — logged once per
    organization; an API read must never fail on it), and when the
    rendered URL does not depend on the association's id/props (it comes
    out the same with a blank id and no props): such a pattern is the
    organization's general page, not a link to this object.
    """
    if not pattern or not source_id:
        return None
    language = lang or get_language() or settings.LANGUAGE_CODE
    config = _as_mapping(config)
    try:
        rendered = render_link_pattern(
            pattern,
            slug=slug,
            source_id=source_id,
            props=props,
            config=config,
            lang=language,
        )
        blank = _blank_render(
            pattern, slug, json.dumps(config, sort_keys=True, default=str), language
        )
    except (TemplateError, TypeError, ValueError):
        if slug not in _warned:
            _warned.add(slug)
            logger.warning(
                "organization %s: link pattern could not be rendered (%r)",
                slug,
                pattern,
            )
        return None
    if blank is None:
        return None
    return rendered if rendered != blank else None
