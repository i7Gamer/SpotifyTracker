# SPDX-FileCopyrightText: 2026 i7Gamer
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
import subprocess
from unittest.mock import patch

import pytest

from tools import publish_release_index as release

IMAGE = "fixture.invalid/spotify"
TAG = "fake-tag"
DIGESTS = {"amd64": "a" * 64, "arm64": "b" * 64}
BUILDX = ["docker", "buildx", "imagetools"]


def _artifact(directory, arch, digest):
    path = directory / f"digest-{arch}"
    path.mkdir(exist_ok=True)
    (path / digest).touch()


def _index(*, docker=False):
    return {
        "mediaType": release.INDEX_TYPES[docker],
        "schemaVersion": 2,
        "manifests": [
            {"mediaType": release.IMAGE_MANIFEST_TYPES[docker],
             "platform": {"os": "linux", "architecture": arch},
             "digest": f"sha256:{digest}", "size": 800}
            for arch, digest in DIGESTS.items()
        ],
    }


@pytest.mark.parametrize("artifactSet", ["empty", "one", "duplicate", "malformed", "extra"])
def test_bad_digest_artifacts_never_call_buildx(tmp_path, artifactSet):
    if artifactSet != "empty":
        _artifact(tmp_path, "amd64", DIGESTS["amd64"])
    if artifactSet not in ("empty", "one"):
        digest = {
            "duplicate": DIGESTS["amd64"],
            "malformed": "not-a-digest",
            "extra": DIGESTS["arm64"],
        }[artifactSet]
        _artifact(tmp_path, "arm64", digest)
    if artifactSet == "extra":
        _artifact(tmp_path, "arm64", "c" * 64)

    with patch.object(release.subprocess, "run") as docker:
        with pytest.raises(ValueError):
            release.publishIndex(tmp_path, IMAGE, TAG)
        docker.assert_not_called()


@pytest.mark.parametrize("mismatch", ["one", "extra", "wrong-arch", "wrong-os", "wrong-digest", "not-json"])
def test_bad_preview_never_moves_the_tag(tmp_path, mismatch):
    for arch, digest in DIGESTS.items():
        _artifact(tmp_path, arch, digest)
    index = _index()
    manifests = index["manifests"]
    if mismatch == "one":
        manifests.pop()
    elif mismatch == "extra":
        manifests.append(manifests[0])
    elif mismatch == "wrong-arch":
        manifests[0]["platform"]["architecture"] = "arm64"
    elif mismatch == "wrong-os":
        manifests[0]["platform"]["os"] = "windows"
    elif mismatch == "wrong-digest":
        manifests[0]["digest"] = "sha256:" + "c" * 64
    output = "unavailable" if mismatch == "not-json" else json.dumps(index)

    with patch.object(release.subprocess, "run") as docker:
        docker.return_value = subprocess.CompletedProcess([], 0, stdout=output)
        with pytest.raises(ValueError):
            release.publishIndex(tmp_path, IMAGE, TAG)
        assert len(docker.call_args_list) == 1
        assert docker.call_args.args[0][:5] == [*BUILDX, "create", "--dry-run"]


@pytest.mark.parametrize("dockerMediaType", [False, True])
def test_publish_uses_exactly_the_previewed_digests_then_checks_the_tag(tmp_path, dockerMediaType):
    for arch, digest in DIGESTS.items():
        _artifact(tmp_path, arch, digest)
    output = json.dumps(_index(docker=dockerMediaType))
    with patch.object(release.subprocess, "run") as docker:
        docker.return_value = subprocess.CompletedProcess([], 0, stdout=output)
        release.publishIndex(tmp_path, IMAGE, TAG)
        refs = [f"{IMAGE}@sha256:{digest}" for digest in DIGESTS.values()]
        target = f"{IMAGE}:{TAG}"
        assert [call.args[0] for call in docker.call_args_list] == [
            [*BUILDX, "create", "--dry-run", *refs],
            [*BUILDX, "create", "--tag", target, *refs],
            [*BUILDX, "inspect", "--raw", target],
        ]
        assert all(call.kwargs["check"] for call in docker.call_args_list)
