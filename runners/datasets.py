"""Job datasets (runner 0.7.0+): read declarations from workflow.yml and upload the files
steps write to $BENTRA_DATASETS/<name>.json after the workflow steps succeed.

Bentra does the authoritative validation (it vetoes a bad plan); the runner only checks
enough to fail fast and never uploads more than the per-run size limit.
"""
import json
import logging
import os
import time

import requests

logger = logging.getLogger(__name__)

MAX_BYTES_PER_RUN = 1_048_576  # mirrors Bentra's DATASET_MAX_BYTES_PER_RUN
UPLOAD_ATTEMPTS = 3
UPLOAD_TIMEOUT = 30
PUBLISH_STEP_NAME = "Publish datasets"


def declared_datasets(workflow: dict) -> tuple[dict, str]:
    """(declarations, error) from workflow.yml `outputs.datasets`; ({}, "") when absent."""
    outputs = workflow.get("outputs")
    if outputs is None:
        return {}, ""
    if not isinstance(outputs, dict):
        return {}, "'outputs' must be a mapping"
    datasets = outputs.get("datasets")
    if datasets is None:
        return {}, ""
    if not isinstance(datasets, dict) or not datasets:
        return {}, "'outputs.datasets' must be a non-empty mapping of name -> definition"
    for name, spec in datasets.items():
        if not isinstance(spec, dict) or not isinstance(spec.get("columns"), list):
            return {}, f"dataset '{name}' needs a 'columns' list"
    return datasets, ""


def _read(datasets_dir: str, name: str, budget: int) -> tuple[list | None, int, str]:
    path = os.path.join(datasets_dir, f"{name}.json")
    if not os.path.isfile(path):
        return None, 0, f"{name}.json was not written to $BENTRA_DATASETS"
    size = os.path.getsize(path)
    if size > budget:
        return None, size, f"datasets exceed the {MAX_BYTES_PER_RUN}-byte per-run limit"
    try:
        with open(path, encoding="utf-8") as fh:
            rows = json.load(fh)
    except (OSError, ValueError) as exc:
        return None, size, f"{name}.json is not valid JSON: {exc}"
    if not isinstance(rows, list):
        return None, size, f"{name}.json must contain a JSON array of objects"
    return rows, size, ""


def _post(session: requests.Session, url: str, rows: list, sleep) -> tuple[bool, str]:
    """POST with retries on network errors and 5xx; 4xx is final (Bentra rejected the data)."""
    last = ""
    for attempt in range(1, UPLOAD_ATTEMPTS + 1):
        try:
            resp = session.post(url, json={"rows": rows}, timeout=UPLOAD_TIMEOUT)
        except requests.RequestException as exc:
            last = f"upload failed: {exc}"
        else:
            if resp.status_code < 300:
                return True, ""
            try:
                detail = resp.json().get("error") or resp.text
            except ValueError:
                detail = resp.text
            last = f"Bentra rejected the upload (HTTP {resp.status_code}): {detail}"
            if resp.status_code < 500:
                return False, last
        if attempt < UPLOAD_ATTEMPTS:
            sleep(2 ** attempt)
    return False, last


def publish_datasets(
    session: requests.Session,
    api_url: str,
    job_id: str,
    datasets_dir: str,
    names,
    log=lambda message: None,
    sleep=time.sleep,
) -> tuple[bool, str]:
    """Upload every declared dataset. Undeclared files in the directory are ignored."""
    budget = MAX_BYTES_PER_RUN
    base = f"{api_url.rstrip('/')}/api/v1/runner/runs/{job_id}/datasets"
    for name in names:
        rows, size, error = _read(datasets_dir, name, budget)
        if error:
            return False, error
        budget -= size
        ok, error = _post(session, f"{base}/{name}/", rows, sleep)
        if not ok:
            return False, f"{name}: {error}"
        log(f"Published {name}: {len(rows)} rows")
    return True, ""
