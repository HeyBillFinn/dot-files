#!/usr/bin/env python3
"""Look up Stripe Terminal device types from serial numbers.

Examples:
  terminal_device_types.py 713-201-363 552-298-933
  pbpaste | terminal_device_types.py
  terminal_device_types.py --file serials.txt --json

Requires sc-grpcurl and a local ~/stripe/mint/zoolander checkout.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from threading import Lock
import time
from typing import Callable, Iterable


DEFAULT_ZOOLANDER_PATH = Path("~/stripe/mint/zoolander").expanduser()
FENDER_PROTO = "src/proto/com/stripe/terminal/terminal/pub/api/fender/internal_tools_service.proto"
DEVICE_MODEL_PROTO = "src/proto/com/stripe/terminal/terminal/pub/message/common/device_model.proto"
FENDER_HOST = "fender.corp.stripe.com"
FENDER_SERVICE = "com.stripe.terminal.terminal.pub.api.fender.InternalToolsApi"
GRPC_DEADLINE_SECONDS = 10
PROCESS_TIMEOUT_GRACE_SECONDS = 2
UNAVAILABLE_RETRIES = 2
UNAVAILABLE_BACKOFF_SECONDS = 1.0

# Derived from BBPOS_DEVICE_PREFIXES in HardwareModelUtils.java. Longer prefixes
# are tested first because some families share a shorter prefix.
SERIAL_PREFIX_TO_HARDWARE_MODEL = {
    "CHB1": "CHIPPER1X",
    "CHB20": "CHIPPER2X",
    "CHB30": "STRIPEM2",
    "CHB31": "STRIPEM2",
    "STRM2": "STRIPEM2",
    "WPC30": "WISEPAD3",
    "WPC32": "WISEPAD3",
    "CHB6": "WISECUBE",
    "WSC51": "WISEPOS_E",
    "WSCD0": "WISEPOS_E_DEVKIT",
    "STR70": "STRIPE_S700",
    "STR71": "STRIPE_S710",
    "WTH11": "SHOPIFY_ETNA",
    "STU20": "STRIPE_U200",
    "STT60": "STRIPE_T600",
    "SDT60": "STRIPE_T600_DEVKIT",
    "STT61": "STRIPE_T610",
    "SDT61": "STRIPE_T610_DEVKIT",
}


class DeviceNotFound(Exception):
    """Fender did not find the requested device."""


class GrpcCallError(RuntimeError):
    """The Fender lookup failed for a reason other than a missing device."""


GrpcRunner = Callable[[dict, Path, bool], dict]
HardwareProbe = tuple[str, str]

VERIFONE_FIRST_MODELS = (
    "V660P_A_PLUS",
    "V660P_A_PLUS_DEBUG",
    "V660P_A_PLUS_DEVKIT",
)
VERIFONE_LAST_MODELS = (
    "V660PA",
    "V660PA_DEBUG",
)


def is_not_found(message: str) -> bool:
    normalized = message.lower().replace("_", "").replace("-", "")
    return "notfound" in normalized or "not found" in normalized


def is_unavailable(message: str) -> bool:
    normalized = message.lower().replace("_", "").replace("-", "")
    return "unavailable" in normalized


def print_log(level: str, message: str) -> None:
    timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[{timestamp}] [{level}] {message}", file=sys.stderr, flush=True)


def request_serial_number(request: dict) -> str:
    serial_index = request.get("serial_number_index", {})
    serial = serial_index.get("serial_number")
    if isinstance(serial, str) and serial:
        return serial

    device_id = request.get("device_id_index", {}).get("device_id", "")
    if isinstance(device_id, str) and "-" in device_id:
        return device_id.split("-", 1)[1]
    return "unknown serial"


def run_load_device_view(request: dict, zoolander_path: Path, verbose: bool = False) -> dict:
    command = [
        "sc-grpcurl",
        "-plaintext",
        "-import-path",
        str(zoolander_path),
        "-proto",
        FENDER_PROTO,
        "-max-time",
        str(GRPC_DEADLINE_SECONDS),
        "-d",
        json.dumps(request),
        "-unix",
        FENDER_HOST,
        f"{FENDER_SERVICE}/LoadDeviceView",
    ]
    serial = request_serial_number(request)
    if verbose:
        print_log("debug", f"{serial}: request: {json.dumps(request, sort_keys=True)}")

    max_attempts = UNAVAILABLE_RETRIES + 1
    for attempt in range(1, max_attempts + 1):
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=GRPC_DEADLINE_SECONDS + PROCESS_TIMEOUT_GRACE_SECONDS,
            )
        except FileNotFoundError as error:
            raise GrpcCallError("sc-grpcurl was not found on PATH") from error
        except subprocess.TimeoutExpired as error:
            raise GrpcCallError(
                f"sc-grpcurl timed out after {GRPC_DEADLINE_SECONDS} seconds"
            ) from error

        if result.returncode == 0:
            break

        message = result.stderr.strip() or result.stdout.strip()
        if is_not_found(message):
            raise DeviceNotFound(message)
        if is_unavailable(message) and attempt < max_attempts:
            backoff_seconds = UNAVAILABLE_BACKOFF_SECONDS * (2 ** (attempt - 1))
            print_log(
                "retry",
                f"{serial}: Unavailable on attempt {attempt}/{max_attempts}; "
                f"retrying in {backoff_seconds:g}s",
            )
            time.sleep(backoff_seconds)
            continue
        raise GrpcCallError(f"sc-grpcurl failed: {message}")

    try:
        response = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise GrpcCallError(
            f"sc-grpcurl returned invalid JSON: {result.stdout.strip()}"
        ) from error

    if verbose:
        print_log("debug", f"{serial}: response: {json.dumps(response, sort_keys=True)}")
    return response


def infer_hardware_model(serial: str) -> str | None:
    for prefix in sorted(SERIAL_PREFIX_TO_HARDWARE_MODEL, key=len, reverse=True):
        if serial.startswith(prefix):
            return SERIAL_PREFIX_TO_HARDWARE_MODEL[prefix]
    return None


def parse_enum_values(proto_text: str, enum_name: str) -> list[str]:
    enum_match = re.search(
        rf"\benum\s+{re.escape(enum_name)}\s*\{{(?P<body>.*?)^\}}",
        proto_text,
        flags=re.MULTILINE | re.DOTALL,
    )
    if not enum_match:
        raise GrpcCallError(f"Could not find enum {enum_name} in device model proto")

    return re.findall(
        r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*\d+\s*(?:\[[^\]]*\])?\s*;",
        enum_match.group("body"),
        flags=re.MULTILINE,
    )


def load_verifone_hardware_models(zoolander_path: Path) -> list[HardwareProbe]:
    proto_path = zoolander_path / DEVICE_MODEL_PROTO
    try:
        proto_text = proto_path.read_text()
    except OSError as error:
        raise GrpcCallError(f"Could not read {proto_path}: {error}") from error

    third_party_models = [
        model
        for model in parse_enum_values(proto_text, "VerifoneThirdPartyHardware")
        if model != "VERIFONE_MODEL_NOT_SET"
    ]
    return prioritize_verifone_hardware_models(third_party_models)


def prioritize_verifone_hardware_models(
    third_party_models: Iterable[str],
) -> list[HardwareProbe]:
    models = list(third_party_models)
    reserved = set(VERIFONE_FIRST_MODELS + VERIFONE_LAST_MODELS)
    first = [model for model in VERIFONE_FIRST_MODELS if model in models]
    production = [
        model
        for model in models
        if model not in reserved
        and not model.endswith("_DEBUG")
        and not model.endswith("_DEVKIT")
    ]
    debug_and_devkit = [
        model
        for model in models
        if model not in reserved
        and (model.endswith("_DEBUG") or model.endswith("_DEVKIT"))
    ]
    last = [model for model in VERIFONE_LAST_MODELS if model in models]

    ordered_third_party_models = first + production + debug_and_devkit + last
    return [
        ("verifone_third_party_hardware", model)
        for model in ordered_third_party_models
    ] + [("verifone_hardware", "P400")]


def response_device_type(response: dict, fallback: str) -> str:
    reader_view = response.get("readerView") or response.get("reader_view") or {}
    device_type = reader_view.get("deviceType") or reader_view.get("device_type")
    return device_type if isinstance(device_type, str) and device_type else fallback


def run_for_serial(
    runner: GrpcRunner,
    request: dict,
    serial: str,
    zoolander_path: Path,
    verbose: bool,
) -> dict:
    try:
        return runner(request, zoolander_path, verbose)
    except GrpcCallError as error:
        raise GrpcCallError(f"{serial}: {error}") from error


def print_progress(message: str, enabled: bool) -> None:
    if enabled:
        print_log("lookup", message)


def lookup_serial(
    serial: str,
    zoolander_path: Path,
    verifone_models: Iterable[HardwareProbe],
    verbose: bool = False,
    progress: bool = False,
    runner: GrpcRunner = run_load_device_view,
) -> str:
    detail_progress = progress and verbose
    hardware_model = infer_hardware_model(serial)
    if hardware_model:
        print_progress(
            f"{serial}: inferred {hardware_model}; querying Fender",
            detail_progress,
        )
        response = run_for_serial(
            runner,
            {"device_id_index": {"device_id": f"ds_{hardware_model}-{serial}"}},
            serial,
            zoolander_path,
            verbose,
        )
        device_type = response_device_type(response, hardware_model)
        print_progress(f"{serial}: found {device_type}", detail_progress)
        return device_type

    verifone_models = list(verifone_models)
    print_progress(
        f"{serial}: no known prefix; probing {len(verifone_models)} Verifone models",
        detail_progress,
    )
    for index, (model_field, model_name) in enumerate(verifone_models, start=1):
        request = {
            "serial_number_index": {
                "serial_number": serial,
                "device_type": {model_field: model_name},
            }
        }
        print_progress(
            f"{serial}: [{index}/{len(verifone_models)}] trying {model_name}",
            detail_progress,
        )
        try:
            response = run_for_serial(
                runner,
                request,
                serial,
                zoolander_path,
                verbose,
            )
            device_type = response_device_type(response, model_name)
            print_progress(f"{serial}: found {device_type}", detail_progress)
            return device_type
        except DeviceNotFound:
            continue

    print_progress(f"{serial}: not found", detail_progress)
    raise DeviceNotFound(f"Could not find a device with serial number {serial}")


def lookup_serials(
    serials: Iterable[str],
    zoolander_path: Path,
    verifone_models: Iterable[HardwareProbe],
    jobs: int,
    verbose: bool = False,
    progress: bool = False,
) -> dict[str, str | None]:
    if jobs < 1:
        raise ValueError("jobs must be at least 1")

    unique_serials = list(dict.fromkeys(serials))
    models = list(verifone_models)
    total_serials = len(unique_serials)
    completion_lock = Lock()
    completed_serials = 0

    def lookup_one(serial: str) -> str | None:
        nonlocal completed_serials
        try:
            try:
                return lookup_serial(
                    serial,
                    zoolander_path,
                    models,
                    verbose=verbose,
                    progress=progress,
                )
            except DeviceNotFound:
                return None
        finally:
            with completion_lock:
                completed_serials += 1
                remaining_serials = total_serials - completed_serials
                print_progress(
                    f"{completed_serials}/{total_serials} serials completed; "
                    f"{remaining_serials} remaining (finished {serial})",
                    progress,
                )

    if jobs == 1 or len(unique_serials) <= 1:
        device_types = [lookup_one(serial) for serial in unique_serials]
    else:
        with ThreadPoolExecutor(
            max_workers=min(jobs, len(unique_serials)),
            thread_name_prefix="terminal-device-lookup",
        ) as executor:
            device_types = list(executor.map(lookup_one, unique_serials))

    return dict(zip(unique_serials, device_types))


def parse_serial_text(text: str) -> list[str]:
    return [value for value in re.split(r"[\s,]+", text.strip()) if value]


def read_serials(positional: list[str], file_names: list[str]) -> list[str]:
    serials: list[str] = []
    for value in positional:
        serials.extend(parse_serial_text(value))

    for file_name in file_names:
        if file_name == "-":
            serials.extend(parse_serial_text(sys.stdin.read()))
            continue
        try:
            serials.extend(parse_serial_text(Path(file_name).read_text()))
        except OSError as error:
            raise GrpcCallError(f"Could not read {file_name}: {error}") from error

    if not positional and not file_names and not sys.stdin.isatty():
        serials.extend(parse_serial_text(sys.stdin.read()))
    return serials


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Look up Terminal device types for one or more serial numbers."
    )
    parser.add_argument("serial", nargs="*", help="Serial number(s) to look up")
    parser.add_argument(
        "-f",
        "--file",
        action="append",
        default=[],
        help="Read comma- or whitespace-separated serial numbers from FILE; use - for stdin",
    )
    parser.add_argument("--json", action="store_true", help="Output a JSON array instead of TSV")
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show each model probe and Fender request",
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="Suppress lookup progress")
    parser.add_argument(
        "-j",
        "--jobs",
        type=positive_int,
        default=4,
        help="Maximum concurrent serial lookups (default: 4)",
    )
    parser.add_argument(
        "--zoolander",
        type=Path,
        default=DEFAULT_ZOOLANDER_PATH,
        help=f"Zoolander checkout (default: {DEFAULT_ZOOLANDER_PATH})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        serials = read_serials(args.serial, args.file)
        if not serials:
            parser.error("provide at least one serial number as an argument, in a file, or on stdin")

        zoolander_path = args.zoolander.expanduser().resolve()
        if shutil.which("sc-grpcurl") is None:
            raise GrpcCallError("sc-grpcurl was not found on PATH")
        if not (zoolander_path / FENDER_PROTO).is_file():
            raise GrpcCallError(f"Fender proto was not found under {zoolander_path}")

        verifone_models = load_verifone_hardware_models(zoolander_path)
        cache = lookup_serials(
            serials,
            zoolander_path,
            verifone_models,
            jobs=args.jobs,
            verbose=args.verbose,
            progress=not args.quiet,
        )
        rows: list[dict[str, str | None]] = []
        missing = False
        for serial in serials:
            device_type = cache[serial]
            missing = missing or device_type is None
            rows.append({"serial_number": serial, "device_type": device_type})

        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            for row in rows:
                print(f"{row['serial_number']}\t{row['device_type'] or 'NOT_FOUND'}")
        return 1 if missing else 0
    except GrpcCallError as error:
        print_log("error", str(error))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
