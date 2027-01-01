from collections.abc import Iterator
from contextlib import closing, contextmanager


class S3Client:
    def __init__(self, bucket: str) -> None:
        import boto3
        from botocore.config import Config

        self.bucket = bucket
        self.client = boto3.Session().client(
            "s3", config=Config(connect_timeout=10, read_timeout=60, retries={"max_attempts": 3}),
        )

    def list_json_files(self, prefix: str) -> Iterator[str]:
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            for entry in page.get("Contents", []):
                if entry["Key"].endswith(".json"):
                    yield entry["Key"]

    def file_metadata(self, key: str) -> dict[str, str]:
        return self.client.head_object(Bucket=self.bucket, Key=key).get("Metadata", {})

    @contextmanager
    def open_file(self, key: str):
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        with closing(response["Body"]) as body:
            yield body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.client.close()


class S3UploadError(RuntimeError):
    pass


def upload_client():
    try:
        import boto3
    except ModuleNotFoundError as error:
        raise S3UploadError("Install boto3 with: python -m pip install -r requirements.txt") from error
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError

    try:
        session = boto3.Session()
        credentials = session.get_credentials()
        if credentials is None:
            raise S3UploadError("AWS credentials were not found. Check .env or your AWS configuration before crawling.")
        credentials.get_frozen_credentials()
        return session.client("s3", config=Config(
            connect_timeout=10, read_timeout=60, retries={"mode": "standard", "total_max_attempts": 3},
        ))
    except BotoCoreError as error:
        raise S3UploadError(str(error)) from error


def validate_s3_upload() -> None:
    with closing(upload_client()):
        pass


def upload_json(bucket: str, key: str, content: bytes, *, metadata: dict[str, str] | None = None) -> str:
    client = upload_client()
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        with closing(client):
            client.put_object(
                Bucket=bucket,
                Key=key,
                Body=content,
                ContentType="application/json",
                Metadata=metadata or {},
            )
    except (BotoCoreError, ClientError) as error:
        raise S3UploadError(str(error)) from error

    return f"s3://{bucket}/{key}"
