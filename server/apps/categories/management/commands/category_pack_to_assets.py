import json
import shutil
import tempfile
from pathlib import Path
from typing import Any, override

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError, CommandParser

from server.apps.categories.credits import (
    CREDITS_FILENAME,
    build_credits,
    write_credits,
)


def _end_with_newline(path: Path) -> None:
    """End an asset with exactly one newline.

    svgo emits none, the repo's end-of-file hook demands one: normalize
    here, so regenerating a pack is a no-op for git and the hook instead
    of a one-byte diff per asset.
    """
    path.write_bytes(path.read_bytes().rstrip(b"\n") + b"\n")


# NOT registered with django_admin_runner on purpose: this command
# regenerates files inside the repo checkout (assets/) and only makes
# sense run manually on a developer machine when the icon pack changes —
# in a deployed container its output would be lost with the container.
class Command(BaseCommand):
    help = (
        "Regenerate category assets from the iconpacks source of truth. "
        "Copies iconpacks/<pack>/icons (resolving primitive links), runs the "
        "svgo optimize pipeline (category_optimize_svgs) and replaces "
        "server/apps/categories/assets/<pack>/. Writes the pack's license/"
        "attribution next to the assets (<pack>/credits.json) so "
        "category_sync_assets can credit the symbols without iconpacks/."
    )

    @override
    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--pack",
            type=str,
            default=None,
            help="Pack id (iconpacks/ subdirectory). Default: every pack.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would change without writing files.",
        )

    def _resolve(
        self, icons: dict[str, Any], slug: str, variant: str
    ) -> tuple[str, str] | None:
        """Follow variant links to the authored (icon, variant) pair."""
        seen: set[str] = set()
        current = (slug, variant)
        while True:
            key = f"{current[0]}#{current[1]}"
            if key in seen:
                return None  # link cycle
            seen.add(key)
            definition = icons.get(current[0], {}).get("variants", {}).get(current[1])
            if definition is None:
                return None
            if "link" in definition:
                icon_id, _, variant_id = definition["link"].partition("#")
                current = (icon_id, variant_id or variant)
                continue
            return current

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        base = Path("iconpacks")
        assets_root = Path("server/apps/categories/assets")
        pack_id = options.get("pack")
        dry_run = options.get("dry_run", False)

        # Fail fast with a readable message instead of a FileNotFoundError
        # traceback when run outside a checkout that carries iconpacks/ —
        # e.g. in a deployed container (BACKEND-DJANGO-1B).
        if not base.is_dir():
            raise CommandError(
                f"{base}/ not found under {Path.cwd()} — this command "
                "regenerates repo assets from the iconpacks source of truth "
                "and must run from a checkout that includes iconpacks/, "
                "never from a deployed container (its output would be lost "
                "with the container anyway)."
            )

        pack_ids = (
            [pack_id]
            if pack_id
            else sorted(p.name for p in base.iterdir() if (p / "pack.json").is_file())
        )

        for pid in pack_ids:
            pack_dir = base / pid
            try:
                pack = json.loads((pack_dir / "pack.json").read_text())
            except (OSError, json.JSONDecodeError) as e:
                raise CommandError(
                    f"Failed to read pack manifest {pack_dir / 'pack.json'}: {e}"
                ) from e
            icons = pack["icons"]

            with tempfile.TemporaryDirectory() as tmp:
                stage = Path(tmp) / "src"
                wanted: dict[Path, Path] = {}  # staged -> dest asset
                for slug, icon in sorted(icons.items()):
                    for variant in icon.get("variants", {}):
                        resolved = self._resolve(icons, slug, variant)
                        if resolved is None:
                            continue
                        src = pack_dir / "icons" / resolved[0] / f"{resolved[1]}.svg"
                        if not src.is_file():
                            self.stdout.write(
                                self.style.WARNING(
                                    f"skip {pid}/{slug}#{variant}: no file at {src}"
                                )
                            )
                            continue
                        dst_stage = stage / pid / variant / f"{slug}.svg"
                        dst_stage.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dst_stage)
                        wanted[dst_stage] = assets_root / pid / variant / f"{slug}.svg"

                if not wanted:
                    self.stdout.write(self.style.WARNING(f"{pid}: nothing to sync"))
                    continue

                out = Path(tmp) / "out"
                credits = build_credits(pid, pack)
                if dry_run:
                    for _, dest in sorted(wanted.items()):
                        state = (
                            "=" if dest.is_file() and dest.read_bytes() != b"" else "+"
                        )
                        self.stdout.write(f"{'=' if state == '=' else '+'} {dest}")
                    credits_file = assets_root / pid / CREDITS_FILENAME
                    note = "" if credits else "  (no license info)"
                    self.stdout.write(f"{'+' if credits else '-'} {credits_file}{note}")
                    continue

                call_command("category_optimize_svgs", str(stage), "-o", str(out))

                produced = {
                    staged: out / staged.relative_to(stage) for staged in wanted
                }
                missing = sorted(
                    staged.name
                    for staged, path in produced.items()
                    if not path.is_file()
                )
                if missing:
                    # nothing is copied: half-regenerated assets with fresh
                    # credits (or the reverse) must not reach the sync
                    raise CommandError(
                        f"{pid}: svgo produced no output for {', '.join(missing)} — "
                        "assets and credits left unchanged; fix and re-run"
                    )

                replaced = 0
                for staged, dest in sorted(wanted.items()):
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(produced[staged], dest)
                    _end_with_newline(dest)
                    replaced += 1

                # drop stale assets this pack no longer defines
                removed = 0
                for dest in sorted(
                    p
                    for p in (assets_root / pid).glob("*/*.svg")
                    if p not in wanted.values()
                ):
                    dest.unlink()
                    removed += 1

                credits_path = write_credits(assets_root, pid, credits)
                self.stdout.write(
                    self.style.SUCCESS(
                        f"{pid}: {replaced} assets updated"
                        + (f", {removed} stale removed" if removed else "")
                        + (
                            f", credits → {credits_path.name}"
                            if credits_path
                            else ", no license info (credits cleared)"
                        )
                    )
                )
