"""Import the old JSON history (outputs/jobs/*.json) into the database, once.

Before accounts, every finished run was mirrored to `outputs/jobs/<id>.json`,
with its request in `jobs/requests/`, its source card in `jobs/cards/` and its
images in `outputs/images/<id>/`. This copies every run that produced a draft
into the store under the admin's account, uploads its images to Storage, and
skips runs already there — so it is safe to run again.

Reports by default; writes only with --apply.

    SCICOM_ENV=dev  uv run python -m scripts.import_legacy_runs --target dev  --admin-email you@example.org
    SCICOM_ENV=prod uv run python -m scripts.import_legacy_runs --target prod --admin-email you@example.org --apply

`--target` must match SCICOM_ENV, so the prod database is never written to by
a shell that is pointed somewhere else.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from api.history import _has_draft
from api.schema import AgentInput, AgentOutput
from api.store import RunRecord, Store, get_store

_DEFAULT_SOURCE = Path(__file__).resolve().parent.parent / "outputs"


@dataclass
class ImportReport:
    found: int = 0      # mirror files seen
    imported: int = 0   # written (or, without --apply, would be)
    skipped: int = 0    # unreadable, or no draft
    already: int = 0    # already in the store
    images: int = 0     # image files uploaded (or would be)


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _title(out: AgentOutput) -> str:
    for draft in out.platform_outputs:
        for option in draft.title_options:
            if option.strip():
                return option.strip()
    return ""


def import_runs(store: Store, source: Path, admin_id: str, apply: bool) -> ImportReport:
    report = ImportReport()
    jobs = source / "jobs"
    for mirror in sorted(jobs.glob("*.json")) if jobs.is_dir() else []:
        report.found += 1
        session_id = mirror.stem
        try:
            out = AgentOutput.model_validate_json(mirror.read_text(encoding="utf-8"))
        except Exception:
            report.skipped += 1
            continue
        if not _has_draft(out):
            report.skipped += 1
            continue
        if store.get_run(session_id) is not None:
            report.already += 1
            continue

        request_raw = _read_json(jobs / "requests" / f"{session_id}.json")
        try:
            request = AgentInput.model_validate(request_raw) if request_raw else None
        except Exception:
            request = None
        card = _read_json(jobs / "cards" / f"{session_id}.json")
        mtime = mirror.stat().st_mtime
        images = sorted((source / "images" / session_id).glob("*")) if (source / "images" / session_id).is_dir() else []

        report.imported += 1
        report.images += len(images)
        if not apply:
            continue
        for image in images:
            store.put_object(
                "images", f"{admin_id}/{session_id}/{image.name}", image.read_bytes(),
                mimetypes.guess_type(image.name)[0] or "application/octet-stream",
            )
        store.save_run(RunRecord(
            session_id=session_id,
            user_id=admin_id,
            status=out.status.value,
            title=_title(out),
            source=request.source if request else "",
            language=request.language.value if request else "",
            platforms=[d.platform.value for d in out.platform_outputs],
            request=request.model_dump(mode="json") if request else None,
            output=out.model_dump(mode="json"),
            card=card if isinstance(card, dict) else None,
            created_at=mtime,
            finished_at=mtime,
        ))
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--target", choices=["dev", "prod"], required=True)
    parser.add_argument("--admin-email", required=True)
    parser.add_argument("--source", type=Path, default=_DEFAULT_SOURCE)
    parser.add_argument("--apply", action="store_true", help="write (default: report only)")
    args = parser.parse_args(argv)

    env = os.environ.get("SCICOM_ENV", "")
    if env != args.target:
        print(f"--target {args.target} but SCICOM_ENV={env!r}; refusing to write to the wrong project.",
              file=sys.stderr)
        return 2

    store = get_store()
    admin = next((p for p in store.list_profiles() if p.email.lower() == args.admin_email.lower()), None)
    if admin is None:
        print(f"no user with email {args.admin_email} in this project", file=sys.stderr)
        return 2

    report = import_runs(store, args.source, admin.id, args.apply)
    verb = "imported" if args.apply else "would import"
    print(f"found {report.found}: {verb} {report.imported} ({report.images} images), "
          f"already there {report.already}, skipped {report.skipped} (no draft or unreadable)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
