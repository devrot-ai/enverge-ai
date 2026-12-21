"""Tests for durable artifact storage backends."""

from io import BytesIO
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from forge.storage.artifacts import LocalArtifactStore, S3ArtifactStore, local_store_for_uri


def test_local_store_round_trips_files_and_rejects_traversal(tmp_path):
    store = LocalArtifactStore(tmp_path / "store")
    assert store.check_readiness() is None
    source = tmp_path / "world"
    (source / "nested").mkdir(parents=True)
    (source / "nested" / "app.py").write_text("print('world')\n")

    uri = store.store_directory("worlds/world-1", source)
    materialized = store.materialize_directory("worlds/world-1", tmp_path / "restored")
    resolved_store = local_store_for_uri(uri, "worlds/world-1")
    artifact_uri = store.write_bytes("runs/run-1/result.json", b"{}")

    assert uri.startswith("file:")
    assert resolved_store is not None
    assert resolved_store.read_bytes("worlds/world-1/nested/app.py") == (source / "nested" / "app.py").read_bytes()
    assert (materialized / "nested" / "app.py").read_text() == "print('world')\n"
    assert artifact_uri.endswith("runs/run-1/result.json")
    assert store.read_bytes("runs/run-1/result.json") == b"{}"
    with pytest.raises(ValueError, match="relative paths|traversal"):
        store.read_bytes("../outside")


def test_s3_store_round_trips_directories_and_files(tmp_path):
    class MemoryS3:
        def __init__(self):
            self.objects = {}
            self.head_bucket_calls = 0

        def put_object(self, **kwargs):
            self.objects[(kwargs["Bucket"], kwargs["Key"])] = kwargs["Body"]

        def upload_file(self, filename, bucket, key):
            self.objects[(bucket, key)] = Path(filename).read_bytes()

        def download_file(self, bucket, key, filename):
            Path(filename).write_bytes(self.objects[(bucket, key)])

        def get_object(self, **kwargs):
            return {"Body": BytesIO(self.objects[(kwargs["Bucket"], kwargs["Key"])])}

        def head_bucket(self, **kwargs):
            assert kwargs["Bucket"] == "forge-test"
            self.head_bucket_calls += 1

        def list_objects_v2(self, **kwargs):
            keys = sorted(
                key for bucket, key in self.objects if bucket == kwargs["Bucket"] and key.startswith(kwargs["Prefix"])
            )
            return {"Contents": [{"Key": key} for key in keys], "IsTruncated": False}

    client = MemoryS3()
    store = S3ArtifactStore("forge-test", client=client)
    assert store.check_readiness() is None
    assert client.head_bucket_calls == 1
    source = tmp_path / "world"
    source.mkdir()
    (source / "app.py").write_text("print('s3')\n")

    assert store.store_directory("worlds/world-2", source) == "s3://forge-test/worlds/world-2"
    materialized = store.materialize_directory("worlds/world-2", tmp_path / "restored")
    store.write_bytes("runs/run-2/result.json", b'{"ok": true}')

    assert (materialized / "app.py").read_text() == "print('s3')\n"
    assert store.read_bytes("runs/run-2/result.json") == b'{"ok": true}'


def test_s3_client_uses_bounded_network_timeouts(monkeypatch):
    monkeypatch.setenv("FORGELAB_S3_CONNECT_TIMEOUT_SECONDS", "2")
    monkeypatch.setenv("FORGELAB_S3_READ_TIMEOUT_SECONDS", "4")
    store = S3ArtifactStore(
        "forge-test",
        endpoint_url="https://s3.example.invalid",
        access_key_id="test-access-key",
        secret_access_key="test-secret-key",
    )

    config = store._readiness_client.meta.config

    assert store.client is not store._readiness_client
    assert config.connect_timeout == 2
    assert config.read_timeout == 4
    assert config.retries["total_max_attempts"] == 1


def test_s3_bucket_initializer_creates_only_missing_bucket():
    class BucketClient:
        def __init__(self):
            self.exists = False
            self.created = 0

        def head_bucket(self, **kwargs):
            if not self.exists:
                raise ClientError(
                    {"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                    "HeadBucket",
                )

        def create_bucket(self, **kwargs):
            self.exists = True
            self.created += 1

    client = BucketClient()
    store = S3ArtifactStore("forge-test", client=client)

    store.ensure_bucket_exists()
    store.ensure_bucket_exists()

    assert client.created == 1
