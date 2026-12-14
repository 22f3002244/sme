import logging
import os
from functools import lru_cache

import boto3
from botocore.exceptions import BotoCoreError, ClientError


log = logging.getLogger("sortmyentries.email")


@lru_cache(maxsize=1)
def _ses_client():
    region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION")
    return boto3.client("sesv2", region_name=region)


def send_transactional_email(recipient: str, subject: str, text_body: str, html_body: str) -> bool:
    sender = os.getenv("SES_FROM_EMAIL")
    if not sender:
        log.info("SES email skipped because SES_FROM_EMAIL is not configured.")
        return False

    try:
        _ses_client().send_email(
            FromEmailAddress=sender,
            Destination={"ToAddresses": [recipient]},
            Content={
                "Simple": {
                    "Subject": {"Data": subject, "Charset": "UTF-8"},
                    "Body": {
                        "Text": {"Data": text_body, "Charset": "UTF-8"},
                        "Html": {"Data": html_body, "Charset": "UTF-8"},
                    },
                }
            },
        )
    except (BotoCoreError, ClientError):
        log.exception("SES could not send transactional email.")
        return False
    return True
