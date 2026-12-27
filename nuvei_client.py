"""Builds the Nuvei client. Create it once and reuse it, because it keeps its connections open."""

import os

from nuvei import Nuvei


def create_client() -> Nuvei:
    environment = os.environ.get("NUVEI_ENVIRONMENT", "test")
    if environment != "test":
        raise RuntimeError("This example has no login, so it only runs with NUVEI_ENVIRONMENT=test")
    return Nuvei(
        merchant_id=os.environ["NUVEI_MERCHANT_ID"],
        merchant_site_id=os.environ["NUVEI_MERCHANT_SITE_ID"],
        merchant_secret_key=os.environ["NUVEI_SECRET_KEY"],
        environment=environment,
        max_retries=2,  # lookups only: the SDK never repeats a call that moves money
        url_details={"notificationUrl": os.environ.get("NUVEI_NOTIFICATION_URL") or None},
    )
