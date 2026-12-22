import os
import sys
import time
from pathlib import Path

import httpx


def sync_definition() -> None:
    api_id = os.environ.get("RAPIDAPI_ACCOUNT_ID")
    api_key = os.environ.get("RAPIDAPI_ACCESS_KEY")
    version_id = os.environ.get("RAPIDAPI_VERSION_ID")

    if not api_id or not api_key or not version_id:
        print(
            "Error: RAPIDAPI_ACCOUNT_ID, RAPIDAPI_ACCESS_KEY, or RAPIDAPI_VERSION_ID environment variables not set."
        )
        sys.exit(1)

    headers = {
        "x-rapidapi-key": api_key,
        "x-rapidapi-host": "platformv.p.rapidapi.com",
    }

    upload_url = f"https://platformv.p.rapidapi.com/v1/apis/{api_id}/versions/{version_id}"
    print(f"Uploading OpenAPI specification directly to: {upload_url}")

    max_retries = 5
    backoff_time = 2.0
    spec_path = Path("openapi.json")
    if not spec_path.is_file():
        print(f"Error: OpenAPI specification file not found at '{spec_path.resolve()}'.")
        sys.exit(1)

    for attempt in range(1, max_retries + 1):
        try:
            with spec_path.open("rb") as spec_file, httpx.Client(headers=headers, timeout=20.0) as client:
                files = {"file": ("openapi.json", spec_file, "application/json")}
                data = {"fileFormat": "oas"}
                r_upload = client.put(upload_url, files=files, data=data)

            if r_upload.status_code in (200, 201, 204):
                print("Successfully synchronized OpenAPI definition with RapidAPI!")
                sys.exit(0)
            if r_upload.status_code == 429:
                print(
                    f"[Attempt {attempt}/{max_retries}] Received HTTP 429 (Too many requests). "
                    f"Backing off for {backoff_time}s..."
                )
                time.sleep(backoff_time)
                backoff_time *= 2.0
            else:
                print(f"Failed to upload definition (HTTP {r_upload.status_code}): {r_upload.text}")
                sys.exit(1)
        except (httpx.HTTPError, OSError) as exc:
            print(f"An unexpected error occurred on attempt {attempt}: {exc}")
            if attempt == max_retries:
                sys.exit(1)
            time.sleep(backoff_time)
            backoff_time *= 2.0

    print("Failed to sync definition after maximum retries due to rate limiting.")
    sys.exit(1)


if __name__ == "__main__":
    sync_definition()
