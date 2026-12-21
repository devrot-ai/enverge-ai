"""Local and S3-compatible storage for durable ForgeLab artifacts."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from urllib.parse import urlsplit
from urllib.request import url2pathname


class ArtifactStore(Protocol):
    """Storage operations needed by world generation and run execution."""

    def check_readiness(self) -> None: ...

    def artifact_uri(self, key: str) -> str: ...

    def store_directory(self, key: str, source: str | Path) -> str: ...

    def materialize_directory(self, key: str, destination: str | Path) -> Path: ...

    def write_bytes(self, key: str, content: bytes) -> str: ...

    def read_bytes(self, key: str) -> bytes: ...


def _safe_key(key: str) -> str:
    if not key or "\\" in key or key.startswith("/"):
        raise ValueError("Artifact keys must be non-empty relative paths")
    parts = key.split("/")
    if any(part in ("", ".", "..") for part in parts) or ":" in parts[0]:
        raise ValueError("Artifact keys must not contain traversal components")
    return "/".join(parts)


def _reject_symlinks(directory: Path) -> None:
    for root, dirs, files in os.walk(directory, followlinks=False):
        root_path = Path(root)
        for name in (*dirs, *files):
            if (root_path / name).is_symlink():
                raise ValueError("Artifact directories must not contain symbolic links")


def _remove_tree(directory: Path) -> None:
    def handle_readonly(function, path, exc_info):
        try:
            os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
            function(path)
        except OSError:
            raise exc_info[1]

    shutil.rmtree(directory, onerror=handle_readonly)


class LocalArtifactStore:
    """Store artifacts under a local root, suitable for development or a mounted volume."""

    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        relative = PurePosixPath(_safe_key(key))
        path = (self.root / Path(*relative.parts)).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("Artifact key resolves outside the storage root")
        return path

    def check_readiness(self) -> None:
        if not self.root.is_dir() or not os.access(self.root, os.W_OK):
            raise RuntimeError("Local artifact storage is unavailable or not writable")

    def artifact_uri(self, key: str) -> str:
        return self._path(key).as_uri()

    def store_directory(self, key: str, source: str | Path) -> str:
        source_path = Path(source).resolve()
        if not source_path.is_dir():
            raise FileNotFoundError(f"Artifact directory not found: {source_path}")
        destination = self._path(key)
        if source_path == destination:
            return self.artifact_uri(key)
        if source_path.is_relative_to(destination) or destination.is_relative_to(source_path):
            raise ValueError("Source and artifact directories must not contain one another")
        _reject_symlinks(source_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            _remove_tree(destination)
        shutil.copytree(source_path, destination)
        return self.artifact_uri(key)

    def materialize_directory(self, key: str, destination: str | Path) -> Path:
        source = self._path(key)
        if not source.is_dir():
            raise FileNotFoundError(f"Artifact directory not found: {key}")
        _reject_symlinks(source)
        destination_path = Path(destination).resolve()
        if destination_path.exists():
            raise FileExistsError(f"Materialization destination already exists: {destination_path}")
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, destination_path)
        return destination_path

    def write_bytes(self, key: str, content: bytes) -> str:
        destination = self._path(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + ".tmp")
        temporary.write_bytes(content)
        temporary.replace(destination)
        return self.artifact_uri(key)

    def read_bytes(self, key: str) -> bytes:
        return self._path(key).read_bytes()


class S3ArtifactStore:
    """Store artifacts in an S3-compatible bucket, including local MinIO instances."""

    def __init__(
        self,
        bucket: str,
        *,
        endpoint_url: str | None = None,
        region_name: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        client: Any | None = None,
    ):
        if not bucket:
            raise ValueError("An S3 bucket name is required")
        if client is None:
            try:
                import boto3
                from botocore.config import Config
            except ImportError as exc:
                raise RuntimeError("S3 storage requires boto3; install ForgeLab's storage dependencies") from exc
            connect_timeout = int(os.environ.get("FORGELAB_S3_CONNECT_TIMEOUT_SECONDS", "2"))
            read_timeout = int(os.environ.get("FORGELAB_S3_READ_TIMEOUT_SECONDS", "3"))
            if connect_timeout < 1 or read_timeout < 1:
                raise ValueError("S3 readiness timeouts must be positive integers")

            session = boto3.session.Session()
            client_options = {
                "endpoint_url": endpoint_url,
                "region_name": region_name,
                "aws_access_key_id": access_key_id,
                "aws_secret_access_key": secret_access_key,
            }
            client_config = Config(s3={"addressing_style": "path"}) if endpoint_url else None
            client = session.client("s3", **client_options, config=client_config)
            readiness_options: dict[str, Any] = {
                "connect_timeout": connect_timeout,
                "read_timeout": read_timeout,
                "retries": {"total_max_attempts": 1},
            }
            if endpoint_url:
                readiness_options["s3"] = {"addressing_style": "path"}
            readiness_client = session.client("s3", **client_options, config=Config(**readiness_options))
        else:
            readiness_client = client
        self.bucket = bucket
        self.client = client
        self._readiness_client = readiness_client

    def ensure_bucket_exists(self) -> None:
        """Create the configured bucket if it is missing and credentials permit it."""
        from botocore.exceptions import ClientError

        try:
            self.client.head_bucket(Bucket=self.bucket)
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code")
            status_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if error_code not in {"404", "NoSuchBucket", "NotFound"} and status_code != 404:
                raise
            self.client.create_bucket(Bucket=self.bucket)

    def _key(self, key: str) -> str:
        return _safe_key(key)

    def check_readiness(self) -> None:
        self._readiness_client.head_bucket(Bucket=self.bucket)

    def artifact_uri(self, key: str) -> str:
        return f"s3://{self.bucket}/{self._key(key)}"

    def store_directory(self, key: str, source: str | Path) -> str:
        source_path = Path(source).resolve()
        if not source_path.is_dir():
            raise FileNotFoundError(f"Artifact directory not found: {source_path}")
        _reject_symlinks(source_path)
        prefix = self._key(key)
        for path in sorted(source_path.rglob("*")):
            if path.is_file():
                relative_key = path.relative_to(source_path).as_posix()
                object_key = self._key(f"{prefix}/{relative_key}")
                self.client.upload_file(str(path), self.bucket, object_key)
        return self.artifact_uri(key)

    def materialize_directory(self, key: str, destination: str | Path) -> Path:
        prefix = self._key(key).rstrip("/") + "/"
        destination_path = Path(destination).resolve()
        if destination_path.exists():
            raise FileExistsError(f"Materialization destination already exists: {destination_path}")
        destination_path.mkdir(parents=True)
        continuation_token = None
        found_objects = False
        try:
            while True:
                request = {"Bucket": self.bucket, "Prefix": prefix}
                if continuation_token:
                    request["ContinuationToken"] = continuation_token
                response = self.client.list_objects_v2(**request)
                for item in response.get("Contents", []):
                    object_key = item["Key"]
                    relative_key = object_key[len(prefix) :]
                    if not relative_key:
                        continue
                    target = destination_path.joinpath(*PurePosixPath(self._key(relative_key)).parts).resolve()
                    if not target.is_relative_to(destination_path):
                        raise ValueError("S3 object key resolves outside the materialization directory")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    self.client.download_file(self.bucket, object_key, str(target))
                    found_objects = True
                if not response.get("IsTruncated"):
                    break
                continuation_token = response.get("NextContinuationToken")
                if not continuation_token:
                    raise RuntimeError("S3 listing was truncated without a continuation token")
        except Exception:
            shutil.rmtree(destination_path, ignore_errors=True)
            raise
        if not found_objects:
            destination_path.rmdir()
            raise FileNotFoundError(f"Artifact directory not found: {key}")
        return destination_path

    def write_bytes(self, key: str, content: bytes) -> str:
        object_key = self._key(key)
        self.client.put_object(Bucket=self.bucket, Key=object_key, Body=content)
        return self.artifact_uri(object_key)

    def read_bytes(self, key: str) -> bytes:
        response = self.client.get_object(Bucket=self.bucket, Key=self._key(key))
        content = response["Body"].read()
        if not isinstance(content, bytes):
            raise TypeError("S3 artifact body did not return bytes")
        return content


def local_store_for_uri(uri: str, key: str) -> LocalArtifactStore | None:
    """Resolve a local store root from a persisted `file://` artifact URI."""
    parsed_uri = urlsplit(uri)
    if parsed_uri.scheme != "file" or parsed_uri.netloc not in ("", "localhost"):
        return None
    artifact_path = Path(url2pathname(parsed_uri.path)).resolve()
    for _ in _safe_key(key).split("/"):
        artifact_path = artifact_path.parent
    return LocalArtifactStore(artifact_path)


def create_artifact_store(base_dir: str | Path | None = None) -> ArtifactStore:
    """Build the configured local or S3 artifact store."""
    backend = os.environ.get("FORGELAB_ARTIFACT_STORE", "local").strip().lower()
    if backend == "local":
        root = os.environ.get("FORGELAB_ARTIFACT_DIR")
        if not root:
            root = str(Path(base_dir or Path.cwd()) / "artifacts")
        return LocalArtifactStore(root)
    if backend == "s3":
        return S3ArtifactStore(
            bucket=os.environ.get("FORGELAB_S3_BUCKET", ""),
            endpoint_url=os.environ.get("FORGELAB_S3_ENDPOINT_URL"),
            region_name=os.environ.get("FORGELAB_S3_REGION", "us-east-1"),
            access_key_id=os.environ.get("FORGELAB_S3_ACCESS_KEY_ID"),
            secret_access_key=os.environ.get("FORGELAB_S3_SECRET_ACCESS_KEY"),
        )
    raise ValueError("FORGELAB_ARTIFACT_STORE must be 'local' or 's3'")
