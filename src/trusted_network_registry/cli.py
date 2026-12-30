"""Command line interface for the trusted network registry publisher."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .config import load_publisher_config
from .discovery.meraki import MerakiDiscoveryError
from .object_storage import ObjectStorageError, ObjectStorageUploadResult
from .publish import publish_once
from .schema import SchemaError, validate_registry_document
from .unifi_observation import load_observation_config, read_current_observation, submit_observation
from .unifi_registry_preview import preview_unifi_registry


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="trusted-network-registry")
    subcommands = parser.add_subparsers(dest="command", required=True)

    publish = subcommands.add_parser("publish", help="render a registry payload")
    publish.add_argument("--once", action="store_true", help="run exactly once")
    publish.add_argument("--config", required=True, type=Path)
    publish.add_argument("--output", type=Path)
    publish.add_argument("--tfvars-output", type=Path)
    publish.add_argument("--generated-at")

    validate_registry = subcommands.add_parser(
        "validate-registry", help="validate a registry JSON file"
    )
    validate_registry.add_argument("path", type=Path)

    validate_config = subcommands.add_parser(
        "validate-config", help="validate a publisher TOML file"
    )
    validate_config.add_argument("path", type=Path)

    observe = subcommands.add_parser("observe-unifi", help="send one private UniFi observation")
    observe.add_argument("--once", action="store_true", required=True)
    observe.add_argument("--config", required=True, type=Path)

    verify = subcommands.add_parser("verify-unifi-observation", help="read and verify one UniFi observation")
    verify.add_argument("--config", required=True, type=Path)

    preview = subcommands.add_parser("preview-unifi-registry", help="render one local WAN2 registry preview")
    preview.add_argument("--config", required=True, type=Path)
    preview.add_argument("--output", required=True, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "publish":
            if not args.once:
                parser.error("publish requires --once for the MVP execution model")
            upload: ObjectStorageUploadResult | None = None

            def capture_upload(result: ObjectStorageUploadResult) -> None:
                nonlocal upload
                upload = result

            registry = publish_once(
                config_path=args.config,
                output_path=args.output,
                tfvars_output_path=args.tfvars_output,
                generated_at_text=args.generated_at,
                on_upload=capture_upload,
            )
            status: dict[str, object] = {
                "status": "published",
                "entries": registry["summary"]["entry_count"],
            }
            if upload is not None:
                status["upload_receipt"] = {
                    "sha256": upload.sha256,
                    "size_bytes": upload.size_bytes,
                    "version_id": upload.version_id,
                }
            print(json.dumps(status))
            return 0
        if args.command == "validate-registry":
            document = json.loads(args.path.read_text(encoding="utf-8"))
            validate_registry_document(document)
            print(json.dumps({"status": "valid", "path": str(args.path)}))
            return 0
        if args.command == "validate-config":
            load_publisher_config(args.path)
            print(json.dumps({"status": "valid", "path": str(args.path)}))
            return 0
        if args.command == "observe-unifi":
            submit_observation(load_observation_config(args.config))
            print(json.dumps({"status": "observation_uploaded"}))
            return 0
        if args.command == "verify-unifi-observation":
            read_current_observation(load_observation_config(args.config))
            print(json.dumps({"status": "observation_verified"}))
            return 0
        if args.command == "preview-unifi-registry":
            count = preview_unifi_registry(args.config, args.output)
            print(json.dumps({"status": "local_preview", "entries": count}))
            return 0
    except (
        OSError,
        MerakiDiscoveryError,
        ObjectStorageError,
        SchemaError,
        ValueError,
    ) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
