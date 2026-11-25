"""Job datasets (runner 0.7.0+): read declarations from workflow.yml, upload the files steps
write to $BENTRA_DATASETS/<name>.json after the workflow steps succeed, and download other
jobs' datasets (inputs) to $BENTRA_INPUTS/<job>/<dataset>.json before the first step.

Bentra does the authoritative validation (it vetoes a bad plan); the runner only checks
enough to fail fast and never uploads more than the per-run size limit.
"""
import json
import re
import logging
import os
import time

import requests

logger = logging.getLogger(__name__)

MAX_BYTES_PER_RUN = 1_048_576  # mirrors Bentra's DATASET_MAX_BYTES_PER_RUN
UPLOAD_ATTEMPTS = 3
UPLOAD_TIMEOUT = 30
PUBLISH_STEP_NAME = "Publish datasets"
_DATASET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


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
        # The name becomes a file name under $BENTRA_DATASETS and a URL segment.
        if not isinstance(name, str) or not _DATASET_NAME.fullmatch(name):
            return {}, (f"dataset name {name!r} must be letters, digits, '_' or '-' "
                        "(at most 64, starting with a letter or digit)")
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


def declared_inputs(workflow: dict) -> tuple[list, str]:
    """(inputs, error) from workflow.yml `inputs.datasets`; ([], "") when absent."""
    inputs = workflow.get("inputs")
    if inputs is None:
        return [], ""
    if not isinstance(inputs, dict):
        return [], "'inputs' must be a mapping"
    datasets = inputs.get("datasets")
    if datasets is None:
        return [], ""
    if not isinstance(datasets, list) or not datasets:
        return [], "'inputs.datasets' must be a non-empty list of {job, dataset}"
    for item in datasets:
        if not isinstance(item, dict) or not item.get("job") or not item.get("dataset"):
            return [], "each inputs.datasets entry needs 'job' and 'dataset'"
        for key in ("job", "dataset"):
            if "/" in str(item[key]) or str(item[key]).startswith("."):
                return [], f"invalid inputs.datasets {key} '{item[key]}'"
    return datasets, ""


def _get(session: requests.Session, url: str, sleep) -> tuple[dict | None, str]:
    last = ""
    for attempt in range(1, UPLOAD_ATTEMPTS + 1):
        try:
            resp = session.get(url, timeout=UPLOAD_TIMEOUT)
        except requests.RequestException as exc:
            last = f"download failed: {exc}"
        else:
            if resp.status_code < 300:
                try:
                    return resp.json(), ""
                except ValueError:
                    return None, "Bentra returned an invalid response"
            try:
                detail = resp.json().get("error") or resp.text
            except ValueError:
                detail = resp.text
            last = f"Bentra refused the input (HTTP {resp.status_code}): {detail}"
            if resp.status_code < 500:
                return None, last
        if attempt < UPLOAD_ATTEMPTS:
            sleep(2 ** attempt)
    return None, last


def download_inputs(
    session: requests.Session,
    api_url: str,
    job_id: str,
    inputs_dir: str,
    inputs,
    log=lambda message: None,
    sleep=time.sleep,
) -> tuple[bool, str]:
    """Fetch each declared input and write <inputs_dir>/<job>/<dataset>.json (rows only)."""
    base = f"{api_url.rstrip('/')}/api/v1/runner/runs/{job_id}/inputs"
    for item in inputs:
        job, name = str(item["job"]), str(item["dataset"])
        body, error = _get(session, f"{base}/{job}/{name}/", sleep)
        if body is None:
            return False, f"{job}/{name}: {error}"
        target_dir = os.path.join(inputs_dir, job)
        os.makedirs(target_dir, exist_ok=True)
        with open(os.path.join(target_dir, f"{name}.json"), "w", encoding="utf-8") as fh:
            json.dump(body.get("rows", []), fh)
        log(f"Loaded input {job}/{name}: v{body.get('version')}, {len(body.get('rows', []))} rows")
    return True, ""
