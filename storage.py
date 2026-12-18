import mimetypes
import os
from functools import lru_cache
from pathlib import Path, PurePosixPath

import boto3
from botocore.exceptions import ClientError


ROOT = Path(__file__).resolve().parent
INSTANCE = ROOT / "instance"
PRIVATE_ROOT = (INSTANCE / "private").resolve()
S3_BUCKET = os.getenv("S3_BUCKET")
PRIVATE_PREFIXES = ("private/proofs/", "private/transfers/")


def _private_key(key: str) -> str:
    normalized = key.replace("\\", "/")
    path = PurePosixPath(normalized)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("Invalid private object key.")
    value = path.as_posix()
    if not value.startswith(PRIVATE_PREFIXES):
        raise ValueError("Private objects must use an approved storage prefix.")
    return value


def _local_path(key: str) -> Path:
    path = (INSTANCE / Path(*PurePosixPath(_private_key(key)).parts)).resolve()
    if not path.is_relative_to(PRIVATE_ROOT):
        raise ValueError("Private object path escapes private storage.")
    return path



@lru_cache(maxsize=1)
def _s3_client():
    region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "ap-south-1"
    profile = os.getenv("AWS_PROFILE")

    if profile:
        session = boto3.Session(profile_name=profile, region_name=region)
    else:
        session = boto3.Session(region_name=region)

    return session.client("s3")


def put_private_object(key: str, content: bytes, content_type: str) -> None:
    key = _private_key(key)
    if not S3_BUCKET:
        path = _local_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return

    params = {
        "Bucket": S3_BUCKET,
        "Key": key,
        "Body": content,
        "ContentType": content_type,
        "CacheControl": "private, no-store",
    }
    kms_key_id = os.getenv("S3_SSE_KMS_KEY_ID")
    if kms_key_id:
        params.update(ServerSideEncryption="aws:kms", SSEKMSKeyId=kms_key_id)
    else:
        params["ServerSideEncryption"] = "AES256"
    _s3_client().put_object(**params)


def get_private_object(key: str) -> bytes:
    key = _private_key(key)
    if not S3_BUCKET:
        return _local_path(key).read_bytes()

    try:
        response = _s3_client().get_object(Bucket=S3_BUCKET, Key=key)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in {"NoSuchKey", "NotFound", "404"}:
            raise FileNotFoundError(key) from exc
        raise
    with response["Body"] as body:
        return body.read()


def delete_private_object(key: str) -> None:
    key = _private_key(key)
    if not S3_BUCKET:
        _local_path(key).unlink(missing_ok=True)
        return

    client = _s3_client()
    versions = []
    request = {"Bucket": S3_BUCKET, "Prefix": key}
    while True:
        page = client.list_object_versions(**request)
        for item in page.get("Versions", []) + page.get("DeleteMarkers", []):
            if item.get("Key") == key:
                versions.append({"Key": key, "VersionId": item["VersionId"]})
        if not page.get("IsTruncated"):
            break
        request["KeyMarker"] = page["NextKeyMarker"]
        if page.get("NextVersionIdMarker"):
            request["VersionIdMarker"] = page["NextVersionIdMarker"]
        else:
            request.pop("VersionIdMarker", None)

    for offset in range(0, len(versions), 1000):
        response = client.delete_objects(
            Bucket=S3_BUCKET,
            Delete={"Objects": versions[offset:offset + 1000], "Quiet": True},
        )
        if response.get("Errors"):
            raise RuntimeError("S3 did not delete all private object versions.")


def private_object_exists(key: str) -> bool:
    key = _private_key(key)
    if not S3_BUCKET:
        return _local_path(key).is_file()
    try:
        _s3_client().head_object(Bucket=S3_BUCKET, Key=key)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in {"NoSuchKey", "NotFound", "404"}:
            return False
        raise
    return True


def local_private_path(key: str) -> Path:
    return _local_path(key)


def upload_existing_local_object(key: str) -> None:
    if not S3_BUCKET:
        raise RuntimeError("Set S3_BUCKET before migrating private uploads.")
    path = _local_path(key)
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    put_private_object(key, path.read_bytes(), content_type)
