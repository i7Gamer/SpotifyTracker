# SPDX-FileCopyrightText: 2026 i7Gamer
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Validate the two smoked image digests and preview their index before tagging."""
import argparse
import json
import re
import subprocess
from pathlib import Path

ARCHITECTURES = ("amd64", "arm64")
DIGEST_FILE = re.compile(r"[0-9a-f]{64}")
INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
IMAGE_MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)


def _readDigests(directory: Path) -> dict[str, str]:
    # Keep the artifact boundaries: a flat merge can silently overwrite an
    # identical file from the other architecture before we compare the digests.
    artifacts = {path.name: path for path in directory.iterdir()}
    if set(artifacts) != {f"digest-{arch}" for arch in ARCHITECTURES}:
        raise ValueError("Expected exactly the amd64 and arm64 digest artifacts.")

    digests = {}
    for arch in ARCHITECTURES:
        artifact = artifacts[f"digest-{arch}"]
        if not artifact.is_dir() or artifact.is_symlink():
            raise ValueError(f"The {arch} digest artifact is not a directory.")
        files = list(artifact.iterdir())
        if (len(files) != 1 or not files[0].is_file() or files[0].is_symlink()
                or not DIGEST_FILE.fullmatch(files[0].name)):
            raise ValueError(f"Expected one valid SHA-256 digest file for {arch}.")
        digests[arch] = f"sha256:{files[0].name}"

    if len(set(digests.values())) != len(ARCHITECTURES):
        raise ValueError("The architecture digests must be distinct.")
    return digests


def _validateIndex(raw: str, expected: dict[str, str]) -> None:
    index = json.loads(raw)
    if (not isinstance(index, dict) or index.get("mediaType") not in INDEX_TYPES
            or index.get("schemaVersion") != 2
            or not isinstance(index.get("manifests"), list)
            or len(index["manifests"]) != len(ARCHITECTURES)):
        raise ValueError("Expected a Docker or OCI index with exactly two image manifests.")

    observed = {}
    for descriptor in index["manifests"]:
        if not isinstance(descriptor, dict) or descriptor.get("mediaType") not in IMAGE_MANIFEST_TYPES:
            raise ValueError("The index contains a non-image descriptor.")
        platform = descriptor.get("platform")
        if not isinstance(platform, dict) or platform.get("os") != "linux":
            raise ValueError("Each input must resolve to a Linux image manifest.")
        arch = platform.get("architecture")
        if arch not in ARCHITECTURES or arch in observed:
            raise ValueError("The index must have exactly one amd64 and one arm64 descriptor.")
        observed[arch] = descriptor.get("digest")

    if observed != expected:
        raise ValueError("Index digest/platform pairs do not match the per-architecture build outputs.")


def _imagetools(*args: str, captureOutput: bool = False) -> str:
    result = subprocess.run(["docker", "buildx", "imagetools", *args],
                            check=True, text=True, stdout=subprocess.PIPE if captureOutput else None)
    return result.stdout


def publishIndex(directory: Path, image: str, tag: str) -> None:
    expected = _readDigests(directory)
    refs = [f"{image}@{expected[arch]}" for arch in ARCHITECTURES]
    # Buildx resolves the inputs through the authenticated registry and reads
    # their platform metadata. No tags are written by the dry run. Publish
    # from the same immutable digests, never from mutable source tags.
    candidate = _imagetools("create", "--dry-run", *refs, captureOutput=True)
    _validateIndex(candidate, expected)
    target = f"{image}:{tag}"
    _imagetools("create", "--tag", target, *refs)
    _validateIndex(_imagetools("inspect", "--raw", target, captureOutput=True), expected)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("image")
    parser.add_argument("tag")
    args = parser.parse_args()
    try:
        publishIndex(args.directory, args.image, args.tag)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Release index validation failed: {error}\n")


if __name__ == "__main__":
    main()
