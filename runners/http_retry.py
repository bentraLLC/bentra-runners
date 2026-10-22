"""Retry runner → Bentra setup calls through a Bentra deploy or a network blip.

Connection errors and 5xx are retried with backoff (1+2+4s by default); anything below
500 is returned to the caller to judge. Every call wrapped here is a read or idempotent.
"""
import os
import time

import requests

SETUP_ATTEMPTS = int(os.environ.get("SETUP_ATTEMPTS", 4))
_sleep = time.sleep  # tests patch this


def send_with_retry(send, attempts: int = SETUP_ATTEMPTS):
    """Call ``send()`` until it returns a response below 500, or attempts run out.

    Returns the last response; re-raises the last ``RequestException``.
    """
    for attempt in range(1, attempts + 1):
        try:
            resp = send()
        except requests.RequestException:
            if attempt == attempts:
                raise
        else:
            if resp.status_code < 500 or attempt == attempts:
                return resp
        _sleep(2 ** (attempt - 1))
