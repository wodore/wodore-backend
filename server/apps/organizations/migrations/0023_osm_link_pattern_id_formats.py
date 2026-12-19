from django.db import migrations

#: Hut sources store the bare OSM id with ``props.osm_type``; the OSM
#: importer stores ``"<type>/<id>"`` with empty props. Both must render
#: ``https://www.openstreetmap.org/<type>/<id>``.
PREVIOUS = "https://www.openstreetmap.org/{{props.osm_type}}/{{id}}"
BOTH_ID_FORMATS = (
    "https://www.openstreetmap.org/"
    "{% if props.osm_type %}{{props.osm_type}}/{% endif %}{{id}}"
)


def accept_both_id_formats(apps, schema_editor):
    Organization = apps.get_model("organizations", "Organization")
    Organization.objects.filter(slug="osm", link_hut_pattern=PREVIOUS).update(
        link_hut_pattern=BOTH_ID_FORMATS
    )


def restore_previous(apps, schema_editor):
    Organization = apps.get_model("organizations", "Organization")
    Organization.objects.filter(slug="osm", link_hut_pattern=BOTH_ID_FORMATS).update(
        link_hut_pattern=PREVIOUS
    )


class Migration(migrations.Migration):
    dependencies = [
        ("organizations", "0022_content_hash_logo_files"),
    ]

    operations = [
        migrations.RunPython(accept_both_id_formats, restore_previous),
    ]
