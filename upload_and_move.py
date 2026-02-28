#!/usr/bin/env python3
import argparse
import os
import sys
from pathlib import Path
from typing import Iterator, Optional

from google.cloud import storage
from google.api_core.exceptions import GoogleAPIError, NotFound, Conflict


DEFAULT_EXCLUDES = {
    ".git", ".hg", ".svn",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".venv", "venv", "node_modules",
    ".DS_Store",
}


def iter_files_recursively(root: Path, exclude_dirs: set[str]) -> Iterator[Path]:
    """
    Recursively iterates all files under `root`, excluding directories.
    Returns absolute file paths.
    """
    for p in root.rglob("*"):
        if p.is_dir():
            continue
        # Exclude by directory name at any depth
        if any(part in exclude_dirs for part in p.parts):
            continue
        yield p


def normalize_prefix(prefix: str) -> str:
    if not prefix:
        return ""
    prefix = prefix.lstrip("/")
    if not prefix.endswith("/"):
        prefix += "/"
    return prefix


def gcs_object_name_for_file(base_dir: Path, file_path: Path, prefix: str) -> str:
    rel = file_path.relative_to(base_dir).as_posix()
    return f"{prefix}{rel}"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Recursively uploads files from a directory (resolved from the current working directory) "
            "to Google Cloud Storage."
        )
    )

    parser.add_argument("--bucket", required=True, help="Destination bucket name (required).")
    parser.add_argument("--prefix", default="", help="Object name prefix (folder). Example: uploads/")

    parser.add_argument(
        "--source-dir",
        default=".",
        help="Source directory to scan (relative to where the command is executed). Default: '.'",
    )

    parser.add_argument(
        "--storage-endpoint",
        default=None,
        help=(
            "Optional Storage API endpoint override. If omitted, the client uses Google defaults. "
            "This can also be provided via STORAGE_ENDPOINT_URL."
        ),
    )

    # GCP-specific knobs (optional, env-backed)
    parser.add_argument(
        "--project",
        default=None,
        help="GCP project ID. If omitted, uses GOOGLE_CLOUD_PROJECT / GCLOUD_PROJECT / ADC defaults.",
    )

    parser.add_argument(
        "--credentials",
        default=None,
        help="Path to a service account JSON key file. If omitted, uses GOOGLE_APPLICATION_CREDENTIALS / ADC defaults.",
    )

    parser.add_argument(
        "--create-bucket",
        action="store_true",
        help="Create the bucket if it does not exist.",
    )

    parser.add_argument(
        "--exclude-dir",
        action="append",
        default=[],
        help="Directory name to exclude. Repeatable. Example: --exclude-dir .git --exclude-dir node_modules",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not upload; only print what would be uploaded.",
    )

    return parser.parse_args()


def resolve_source_dir(source_dir_arg: str) -> Path:
    """
    Resolves the source directory relative to the current working directory (CWD).
    If an absolute path is provided, it is used as-is.
    """
    p = Path(source_dir_arg)
    if p.is_absolute():
        return p.resolve()
    return (Path.cwd() / p).resolve()


def resolve_project_id(cli_project: Optional[str]) -> Optional[str]:
    return (
        cli_project
        or os.getenv("GOOGLE_CLOUD_PROJECT")
        or os.getenv("GCLOUD_PROJECT")
    )


def resolve_credentials_path(cli_credentials: Optional[str]) -> Optional[str]:
    return cli_credentials or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")


def build_gcs_client(project: Optional[str], credentials_path: Optional[str]) -> storage.Client:
    """
    Creates a GCS client.

    Endpoint selection:
    - By default, the client uses Google Cloud Storage endpoints.
    - If a custom endpoint is required (e.g., for local development), provide it via the
      `--storage-endpoint` flag or the `STORAGE_ENDPOINT_URL` environment variable.

    Authentication:
    - If `credentials_path` is provided, it is used.
    - Otherwise, Application Default Credentials (ADC) are used.
    """
    if credentials_path:
        return storage.Client.from_service_account_json(credentials_path, project=project)
    return storage.Client(project=project)


def ensure_bucket_exists(
    client: storage.Client,
    bucket_name: str,
    project: Optional[str],
) -> None:
    """Ensures the bucket exists; if not found, creates it."""
    try:
        client.get_bucket(bucket_name)
        return
    except NotFound:
        pass

    # Create bucket
    bucket = client.bucket(bucket_name)
    # In real GCP, the project is mandatory for create_bucket().
    # In emulator, it is usually fine, but we still provide it if available.
    client.create_bucket(bucket, project=project)


def main() -> int:
    args = parse_args()

    cwd = Path.cwd().resolve()
    base_dir = resolve_source_dir(args.source_dir)

    if not base_dir.exists() or not base_dir.is_dir():
        print(f"[ERROR] Invalid --source-dir: {base_dir}", file=sys.stderr)
        return 2

    prefix = normalize_prefix(args.prefix)

    exclude_dirs = set(DEFAULT_EXCLUDES)
    exclude_dirs.update(args.exclude_dir)

    project = resolve_project_id(args.project)
    credentials_path = resolve_credentials_path(args.credentials)

    storage_endpoint = (
        args.storage_endpoint
        or os.getenv("STORAGE_ENDPOINT_URL")
        or os.getenv("STORAGE_EMULATOR_HOST")
    )

    # google-cloud-storage uses STORAGE_EMULATOR_HOST to redirect requests.
    # We set it when a custom endpoint is provided, without hard-coding any environment assumption.
    if storage_endpoint:
        os.environ["STORAGE_EMULATOR_HOST"] = storage_endpoint

    try:
        client = build_gcs_client(project=project, credentials_path=credentials_path)
    except Exception as e:
        print(f"[ERROR] Failed to create GCS client: {e}", file=sys.stderr)
        return 2

    files = list(iter_files_recursively(base_dir, exclude_dirs))

    if not files:
        print("[INFO] No files found to upload.")
        print(f"[INFO] CWD: {cwd}")
        print(f"[INFO] Source dir: {base_dir}")
        return 0

    print(f"[INFO] CWD: {cwd}")
    print(f"[INFO] Source dir: {base_dir}")
    print(f"[INFO] Bucket: {args.bucket}")
    print(f"[INFO] Prefix: {prefix or '(empty)'}")
    print(f"[INFO] Project: {project or '(default/ADC)'}")
    print(f"[INFO] Storage endpoint: {storage_endpoint or '(default)'}")
    print(f"[INFO] Files found: {len(files)}")

    if args.dry_run:
        for f in files:
            obj_name = gcs_object_name_for_file(base_dir, f, prefix)
            print(f"[DRY-RUN] Upload {f} -> gs://{args.bucket}/{obj_name}")
        return 0

    # Optionally ensure the bucket exists
    if args.create_bucket:
        try:
            ensure_bucket_exists(client, args.bucket, project=project)
            print(f"[INFO] Bucket ensured: {args.bucket}")
        except Conflict:
            # Bucket exists (or emulator responded in a race)
            pass
        except GoogleAPIError as e:
            print(f"[ERROR] Failed to ensure bucket exists: {e}", file=sys.stderr)
            return 1

    bucket = client.bucket(args.bucket)

    uploaded = 0
    failed = 0

    for f in files:
        obj_name = gcs_object_name_for_file(base_dir, f, prefix)
        try:
            blob = bucket.blob(obj_name)
            # upload_from_filename handles streaming; no need to load file into memory
            blob.upload_from_filename(str(f))
            uploaded += 1
            print(f"[OK] {f.relative_to(base_dir)} -> gs://{args.bucket}/{obj_name}")
        except GoogleAPIError as e:
            failed += 1
            print(f"[FAIL] {f.relative_to(base_dir)} -> gs://{args.bucket}/{obj_name} | {e}", file=sys.stderr)
        except Exception as e:
            failed += 1
            print(f"[FAIL] {f.relative_to(base_dir)} -> gs://{args.bucket}/{obj_name} | {e}", file=sys.stderr)

    print(f"[SUMMARY] uploaded={uploaded} failed={failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())