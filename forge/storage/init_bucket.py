"""Create the configured development artifact bucket before service startup."""

from __future__ import annotations

import time

from botocore.exceptions import ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError

from forge.storage.artifacts import S3ArtifactStore, create_artifact_store


def main() -> None:
    store = create_artifact_store()
    if not isinstance(store, S3ArtifactStore):
        raise RuntimeError("Bucket initialization requires FORGELAB_ARTIFACT_STORE=s3")
    for attempt in range(30):
        try:
            store.ensure_bucket_exists()
            return
        except (ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError):
            if attempt == 29:
                raise
            time.sleep(2)


if __name__ == "__main__":
    main()
