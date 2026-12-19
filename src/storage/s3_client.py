from contextlib import closing


class S3UploadError(RuntimeError):
    pass


def upload_json(bucket: str, key: str, content: bytes) -> str:
    try:
        import boto3
    except ModuleNotFoundError as error:
        raise S3UploadError("Install boto3 with: python -m pip install -r requirements.txt") from error

    from botocore.exceptions import BotoCoreError, ClientError

    try:
        with closing(boto3.Session().client("s3")) as client:
            client.put_object(
                Bucket=bucket,
                Key=key,
                Body=content,
                ContentType="application/json",
            )
    except (BotoCoreError, ClientError) as error:
        raise S3UploadError(str(error)) from error

    return f"s3://{bucket}/{key}"
