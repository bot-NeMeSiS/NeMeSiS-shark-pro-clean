"""Read-only Render deployment and sports evidence certification."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from engines.canonical_assets import canonical_css_href, css_digest
from hashlib import sha256
ACTIVE_VERSION = (ROOT / "VERSION.txt").read_text(encoding="utf-8-sig").strip()
ACTIVE_VERSION_TAG = re.match(r"^(V\d+)", ACTIVE_VERSION)
if ACTIVE_VERSION_TAG is None:
    raise RuntimeError("VERSION.txt does not start with a canonical V-number")
try:
    MADRID = ZoneInfo("Europe/Madrid")
except Exception:  # Windows runners may not ship the IANA database.
    MADRID = datetime.now().astimezone().tzinfo
EXPECTED_CACHE = f"NEMESIS_CACHE_{ACTIVE_VERSION_TAG.group(1)}"
PUBLIC_ROUTES = {
    "/": 200,
    "/calendar": 200,
    "/live": 200,
    "/picks": 200,
    "/shark": 200,
    "/telegram": 200,
    "/api/runtime-version": 200,
    "/api/health": 200,
    "/api/realtime/sports": 200,
    "/manifest.json": 200,
    "/service-worker.js": 200,
    "/ruta-inventada": 404,
}
LATENCY_TARGET_MS = {
    "/": 1000,
    "/calendar": 2000,
    "/live": 2000,
    "/picks": 2000,
    "/shark": 5000,
    "/api/runtime-version": 2000,
    "/api/realtime/sports": 2000,
}
SECRET_PATTERNS = (
    re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"),
)


def _request(base_url: str, path: str, timeout: int = 30) -> dict[str, Any]:
    url = urllib.parse.urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "NeMeSiS-Post-Deploy-Certifier/2.0",
            "Accept": "application/json,text/html,text/plain,*/*",
            "Cache-Control": "no-cache",
        },
        method="GET",
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            status = int(response.status)
            final_url = response.geturl()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        status = int(exc.code)
        final_url = exc.geturl()
    except Exception as exc:  # Network errors are reported without leaking internals.
        return {
            "path": path,
            "status": 0,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "final_url": url,
            "body": "",
            "error": type(exc).__name__,
        }
    return {
        "path": path,
        "status": status,
        "latency_ms": int((time.perf_counter() - started) * 1000),
        "final_url": final_url,
        "body": body,
        "error": None,
    }


def _json_response(base_url: str, path: str) -> tuple[dict[str, Any], dict[str, Any]]:
    response = _request(base_url, path)
    try:
        payload = json.loads(response["body"])
    except (TypeError, json.JSONDecodeError):
        response["json_state"] = "invalid_json"
        return {}, response
    response["json_state"] = "object" if isinstance(payload, dict) else "not_object"
    return payload if isinstance(payload, dict) else {}, response


def _sports_probe_evidence(response: dict[str, Any]) -> dict[str, Any]:
    """Keep the first observation without response bodies or redirected URLs."""
    status = response["status"]
    json_state = response["json_state"]
    if status == 0:
        failure_kind = "transport"
    elif status != 200:
        failure_kind = "http"
    elif json_state == "invalid_json":
        failure_kind = "json_decode"
    elif json_state != "object":
        failure_kind = "json_shape"
    else:
        failure_kind = None
    # Only fixed exception names may enter the report. Never include exception
    # messages, response content, headers or a redirect carrying credentials.
    transport_error = response.get("error")
    safe_transport_errors = {
        "TimeoutError", "URLError", "ConnectionError", "ConnectionResetError",
        "ConnectionRefusedError", "RemoteDisconnected", "SSLError", "OSError",
        "IncompleteRead", "BadStatusLine",
    }
    error_type = None
    if failure_kind == "transport":
        error_type = transport_error if transport_error in safe_transport_errors else "TransportError"
    elif failure_kind == "http":
        error_type = "HTTPError"
    elif failure_kind == "json_decode":
        error_type = "JSONDecodeError"
    elif failure_kind == "json_shape":
        error_type = "JSONNotObject"
    return {
        "path": "/api/realtime/sports",
        "status": status,
        "latency_ms": response["latency_ms"],
        "failure_kind": failure_kind,
        "error_type": error_type,
        "json_state": json_state if status == 200 else "not_evaluated",
        "payload_evaluable": failure_kind is None,
        "contract_status": "NOT_EVALUATED",
    }


def _sports_schema_issues(payload: dict[str, Any]) -> list[str]:
    """Validate observed field types before counting or coercing remote data.

    This endpoint's full snapshot requires both arrays and both live counters.
    Missing or malformed evidence cannot become an observed zero or abort QA.
    Only fixed field names enter the report; remote values are never echoed.
    """
    issues: list[str] = []
    for field in ("matches", "live"):
        if field not in payload or (
            not isinstance(payload[field], list)
            or any(not isinstance(item, dict) for item in payload[field])
        ):
            issues.append(field)
    counts = payload.get("counts")
    if not isinstance(counts, dict):
        issues.append("counts")
    else:
        for field in ("live", "stale_live"):
            if field not in counts or type(counts[field]) is not int or counts[field] < 0:
                issues.append("counts." + field)
    if "poll_after_seconds" in payload:
        poll = payload["poll_after_seconds"]
        if type(poll) is not int or poll < 0:
            issues.append("poll_after_seconds")
    for field in ("last_safe_sync", "provider_status"):
        if field in payload and payload[field] is not None and not isinstance(payload[field], str):
            issues.append(field)
    return issues


def _parse_offsets(value: str) -> list[int]:
    try:
        offsets = sorted({int(part.strip()) for part in value.split(",") if part.strip()})
    except ValueError as exc:
        raise ValueError("check offsets must be comma-separated integers") from exc
    if not offsets or offsets[0] != 0 or any(item < 0 or item > 3600 for item in offsets):
        raise ValueError("check offsets must start at 0 and stay between 0 and 3600 seconds")
    return offsets


def _parse_timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=MADRID)
        return parsed.astimezone(MADRID)
    except (ValueError, OverflowError):
        return None


def _secret_found(text: str) -> bool:
    return any(pattern.search(text or "") for pattern in SECRET_PATTERNS)


def _live_has_evidence(item: dict[str, Any]) -> bool:
    score = item.get("home_score") is not None and item.get("away_score") is not None
    minute = item.get("minute") is not None
    explicit_phase = str(item.get("status") or "").lower() in {"live", "halftime"}
    return bool(score or minute or explicit_phase)


def _wait_for_expected_runtime(
    base_url: str,
    expected_version: str,
    expected_sha: str,
    timeout_seconds: int,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    deadline = time.monotonic() + max(0, timeout_seconds)
    attempts: list[dict[str, Any]] = []
    last_payload: dict[str, Any] = {}
    while True:
        payload, response = _json_response(base_url, "/api/runtime-version?compact=1")
        last_payload = payload
        attempt = {
            "status": response["status"],
            "version": payload.get("version"),
            "sha": payload.get("git_commit_hint"),
        }
        attempts.append(attempt)
        if (
            response["status"] == 200
            and payload.get("version") == expected_version
            and payload.get("git_commit_hint") == expected_sha
        ):
            return "DEPLOY_CONFIRMED", payload, attempts
        if time.monotonic() >= deadline:
            if response["status"] == 0 or response["status"] >= 500:
                return "RUNTIME_ERROR", last_payload, attempts
            if payload.get("version") == expected_version and payload.get("git_commit_hint") != expected_sha:
                return "WRONG_SHA", last_payload, attempts
            return "DEPLOY_TIMEOUT", last_payload, attempts
        time.sleep(20)


def _probe(
    base_url: str,
    label: str,
    expected_version: str,
    expected_sha: str,
) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    runtime, runtime_response = _json_response(base_url, "/api/runtime-version?compact=1")
    sports, sports_response = _json_response(base_url, "/api/realtime/sports")
    sports_probe = _sports_probe_evidence(sports_response)
    schema_issues = _sports_schema_issues(sports) if sports_probe["payload_evaluable"] else []

    if runtime_response["status"] != 200:
        errors.append("runtime_http_failure")
    if runtime.get("version") != expected_version:
        errors.append("runtime_version_mismatch")
    if runtime.get("git_commit_hint") != expected_sha:
        errors.append("runtime_sha_mismatch")
    if runtime.get("version_files_match") is not True:
        errors.append("version_files_mismatch")
    if runtime.get("deployment_alignment_status") != "aligned_local_files":
        errors.append("deployment_alignment_failure")
    warnings.append("sentinel_admin_review_required_not_checked_by_public_certifier")
    matches: list[dict[str, Any]] = []
    live: list[dict[str, Any]] = []
    public_stale: list[dict[str, Any]] = []
    false_live: list[dict[str, Any]] = []
    sync_age_seconds = None
    if sports_response["status"] != 200:
        errors.append("sports_api_http_failure")
    elif sports_probe["failure_kind"] == "json_decode":
        errors.append("sports_api_json_invalid")
    elif sports_probe["failure_kind"] == "json_shape":
        errors.append("sports_api_payload_not_object")
    elif schema_issues:
        errors.extend("sports_api_schema_invalid:" + field for field in schema_issues)
        sports_probe.update({
            "failure_kind": "json_schema", "error_type": "JSONContractShape",
            "payload_evaluable": False, "contract_status": "FAIL",
        })
    else:
        sports_error_start = len(errors)
        matches = [item for item in sports.get("matches") or [] if isinstance(item, dict)]
        live = [item for item in sports.get("live") or [] if isinstance(item, dict)]
        public_stale = [item for item in matches if item.get("is_stale") is True]
        false_live = [
            item
            for item in live
            if item.get("is_stale") is True or item.get("is_live") is not True or not _live_has_evidence(item)
        ]
        if sports.get("no_external_calls") is not True:
            errors.append("sports_render_external_call_guard_missing")
        if public_stale:
            errors.append(f"public_stale_live:{len(public_stale)}")
        if false_live:
            errors.append(f"false_live:{len(false_live)}")
        if int((sports.get("counts") or {}).get("live") or 0) != len(live):
            errors.append("live_counter_mismatch")
        recovery = sports.get("local_recovery_pending", False)
        if type(recovery) is not bool or (recovery and int((sports.get("counts") or {}).get("stale_live") or 0) < 1):
            errors.append("invalid_local_recovery_poll")
        if recovery is True:
            warnings.append("local_recovery_poll_is_public_declaration_not_end_to_end_verification")
        expected_poll = 45 if live or recovery is True else 180
        if int(sports.get("poll_after_seconds") or 0) != expected_poll:
            errors.append("polling_interval_mismatch")

        last_sync = _parse_timestamp(sports.get("last_safe_sync"))
        if last_sync is None:
            errors.append("sports_last_sync_missing")
        else:
            sync_age_seconds = max(0, int((datetime.now(MADRID) - last_sync).total_seconds()))
            if sync_age_seconds > 1200:
                errors.append("sports_data_stale")
        sports_probe["contract_status"] = "FAIL" if len(errors) > sports_error_start else "PASS"

    routes: list[dict[str, Any]] = []
    five_xx = 0
    for path, expected_status in PUBLIC_ROUTES.items():
        response = _request(base_url, path)
        body = response.pop("body")
        if response["status"] >= 500:
            five_xx += 1
        if response["status"] != expected_status:
            errors.append(f"route_status:{path}:{response['status']}")
        if "Traceback (most recent call last)" in body or "FileNotFoundError" in body:
            errors.append(f"unsafe_error_body:{path}")
        if _secret_found(body):
            errors.append(f"secret_pattern_exposed:{path}")
        target = LATENCY_TARGET_MS.get(path)
        if target and response["latency_ms"] > target:
            warnings.append(f"latency_target:{path}:{response['latency_ms']}ms>{target}ms")
        if response["latency_ms"] > 20000:
            errors.append(f"route_timeout_risk:{path}")
        routes.append(response)
    if five_xx:
        errors.append(f"five_xx:{five_xx}")

    home = _request(base_url, "/")
    css_href = canonical_css_href(home["body"], expected_version)
    if not css_href:
        errors.append("home_css_asset_version_mismatch")
    else:
        css_response = _request(base_url, css_href)
        expected_digest = css_digest(ROOT)
        actual_digest = sha256(css_response["body"].encode("utf-8")).hexdigest()
        if css_response["status"] != 200:
            errors.append("canonical_css_asset_http_failure")
        if not expected_digest or actual_digest != expected_digest:
            errors.append("canonical_css_asset_content_mismatch")
    service_worker = _request(base_url, "/service-worker.js")
    if EXPECTED_CACHE not in service_worker["body"]:
        errors.append("service_worker_asset_mismatch")
    manifest, manifest_response = _json_response(base_url, "/manifest.json")
    if manifest_response["status"] != 200 or not manifest:
        errors.append("manifest_invalid")

    return {
        "label": label,
        "checked_at_madrid": datetime.now(MADRID).isoformat(timespec="seconds"),
        "status": "PASS" if not errors else "FAIL",
        "certification_scope": "public_runtime_and_routes_only",
        "version": runtime.get("version"),
        "sha": runtime.get("git_commit_hint"),
        "sentinel_admin_review": "NOT_CHECKED_REQUIRES_AUTHENTICATED_ADMIN",
        "runtime_diagnostics_scope": "public_readiness_only",
        "sports_probe": sports_probe,
        "matches": len(matches) if sports_probe["payload_evaluable"] else None,
        "live": len(live) if sports_probe["payload_evaluable"] else None,
        "stale_live_diagnostic": int((sports.get("counts") or {}).get("stale_live") or 0) if sports_probe["payload_evaluable"] else None,
        "public_stale_live": len(public_stale) if sports_probe["payload_evaluable"] else None,
        "false_live": len(false_live) if sports_probe["payload_evaluable"] else None,
        "poll_after_seconds": sports.get("poll_after_seconds") if sports_probe["payload_evaluable"] else None,
        "local_recovery_poll_observed": sports.get("local_recovery_pending") if sports_probe["payload_evaluable"] else None,
        "last_safe_sync": sports.get("last_safe_sync") if sports_probe["payload_evaluable"] else None,
        "sync_age_seconds": sync_age_seconds,
        "provider_status": sports.get("provider_status") if sports_probe["payload_evaluable"] else None,
        "five_xx": five_xx,
        "routes": routes,
        "warnings": warnings,
        "errors": errors,
    }


def _write_report(path: str, payload: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("dry-run", "verify"), required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--expected-version", required=True)
    parser.add_argument("--expected-sha", required=True)
    parser.add_argument("--deployment-timeout", type=int, default=900)
    parser.add_argument("--check-offsets", default="0,120,300")
    parser.add_argument("--report-path")
    args = parser.parse_args()

    offsets = _parse_offsets(args.check_offsets)
    parsed_url = urllib.parse.urlparse(args.base_url)
    if parsed_url.scheme != "https" or not parsed_url.netloc:
        raise SystemExit("base URL must be public HTTPS")
    if args.expected_version != ACTIVE_VERSION:
        raise SystemExit("expected version must match the checked-out release identity")
    if not re.fullmatch(r"[0-9a-f]{40}", args.expected_sha):
        raise SystemExit("expected SHA must be a full lowercase 40-character commit")

    if args.mode == "dry-run":
        result = {
            "status": "DRY_RUN_PASS",
            "version": args.expected_version,
            "sha": args.expected_sha,
            "check_offsets": offsets,
            "network_requests": 0,
            "deploy_requested": False,
            "db_writes": 0,
            "telegram_sends": 0,
            "stripe_actions": 0,
        }
        if args.report_path:
            _write_report(args.report_path, result)
        print(json.dumps(result, indent=2))
        return 0

    deploy_status, runtime, attempts = _wait_for_expected_runtime(
        args.base_url,
        args.expected_version,
        args.expected_sha,
        args.deployment_timeout,
    )
    result: dict[str, Any] = {
        "status": deploy_status,
        "deploy_identity_status": deploy_status,
        "certification_scope": "public_runtime_assets_routes_and_sports_only",
        "sentinel_admin_review": "NOT_CHECKED_REQUIRES_AUTHENTICATED_ADMIN",
        "expected_version": args.expected_version,
        "expected_sha": args.expected_sha,
        "actual_version": runtime.get("version"),
        "actual_sha": runtime.get("git_commit_hint"),
        "deployment_attempts": attempts,
        "samples": [],
    }
    if deploy_status != "DEPLOY_CONFIRMED":
        if args.report_path:
            _write_report(args.report_path, result)
        print(json.dumps(result, indent=2))
        return 1

    observation_started = time.monotonic()
    for offset in offsets:
        wait_seconds = observation_started + offset - time.monotonic()
        if wait_seconds > 0:
            time.sleep(wait_seconds)
        sample = _probe(
            args.base_url,
            f"plus_{offset}s" if offset else "immediate",
            args.expected_version,
            args.expected_sha,
        )
        result["samples"].append(sample)
        print(json.dumps({
            "label": sample["label"],
            "status": sample["status"],
            "sha": sample["sha"],
            "public_stale_live": sample["public_stale_live"],
            "false_live": sample["false_live"],
            "sports_probe": sample["sports_probe"],
            "five_xx": sample["five_xx"],
            "warnings": sample["warnings"],
            "errors": sample["errors"],
        }))
        if sample["errors"]:
            result["status"] = (
                "ASSET_MISMATCH"
                if any("asset" in error for error in sample["errors"])
                else "HEALTH_FAILURE"
            )
            break
    result["completed_at_madrid"] = datetime.now(MADRID).isoformat(timespec="seconds")
    if result["status"] == "DEPLOY_CONFIRMED":
        result["status"] = "PUBLIC_RELEASE_VERIFIED_ADMIN_REVIEW_PENDING"
    if args.report_path:
        _write_report(args.report_path, result)
    print(json.dumps({"final_status": result["status"], "samples": len(result["samples"])}, indent=2))
    return 0 if result["status"] == "PUBLIC_RELEASE_VERIFIED_ADMIN_REVIEW_PENDING" else 1


if __name__ == "__main__":
    sys.exit(main())
