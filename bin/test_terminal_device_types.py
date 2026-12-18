#!/usr/bin/env python3

import argparse
import importlib.util
import io
from pathlib import Path
from contextlib import redirect_stderr
from threading import Barrier
import unittest
from unittest.mock import call, patch


SCRIPT_PATH = Path(__file__).with_name("terminal_device_types.py")
SPEC = importlib.util.spec_from_file_location("terminal_device_types", SCRIPT_PATH)
assert SPEC and SPEC.loader
terminal_device_types = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(terminal_device_types)


class TerminalDeviceTypesTest(unittest.TestCase):
    def test_infers_known_hardware_model(self):
        self.assertEqual(
            terminal_device_types.infer_hardware_model("STR7012345"),
            "STRIPE_S700",
        )
        self.assertEqual(
            terminal_device_types.infer_hardware_model("713-201-363"),
            None,
        )

    def test_extracts_serial_number_from_each_request_shape(self):
        self.assertEqual(
            terminal_device_types.request_serial_number(
                {
                    "serial_number_index": {
                        "serial_number": "713-201-363",
                    }
                }
            ),
            "713-201-363",
        )
        self.assertEqual(
            terminal_device_types.request_serial_number(
                {
                    "device_id_index": {
                        "device_id": "ds_STRIPE_S700-STR7012345",
                    }
                }
            ),
            "STR7012345",
        )

    def test_parses_current_and_deprecated_enum_values(self):
        proto = """
enum VerifoneThirdPartyHardware {
  VERIFONE_MODEL_NOT_SET = 0;
  V660P = 1;
  V660PA = 13 [deprecated = true];
}
"""
        self.assertEqual(
            terminal_device_types.parse_enum_values(
                proto, "VerifoneThirdPartyHardware"
            ),
            ["VERIFONE_MODEL_NOT_SET", "V660P", "V660PA"],
        )

    def test_prioritizes_verifone_models(self):
        models = [
            "V660P",
            "V660P_DEBUG",
            "M450",
            "M450_DEVKIT",
            "V660PA",
            "V660PA_DEBUG",
            "V660P_A_PLUS",
            "V660P_A_PLUS_DEBUG",
            "V660P_A_PLUS_DEVKIT",
        ]

        probes = terminal_device_types.prioritize_verifone_hardware_models(models)

        self.assertEqual(
            [model for _, model in probes],
            [
                "V660P_A_PLUS",
                "V660P_A_PLUS_DEBUG",
                "V660P_A_PLUS_DEVKIT",
                "V660P",
                "M450",
                "V660P_DEBUG",
                "M450_DEVKIT",
                "V660PA",
                "V660PA_DEBUG",
                "P400",
            ],
        )

    def test_looks_up_prefixed_serial_by_device_id(self):
        requests = []

        def runner(request, _zoolander_path, _verbose):
            requests.append(request)
            return {"readerView": {"deviceType": "S700"}}

        device_type = terminal_device_types.lookup_serial(
            "STR7012345", Path("/tmp/zoolander"), [], runner=runner
        )

        self.assertEqual(device_type, "S700")
        self.assertEqual(
            requests,
            [{"device_id_index": {"device_id": "ds_STRIPE_S700-STR7012345"}}],
        )

    def test_probes_verifone_models_until_the_serial_matches(self):
        attempted_models = []

        def runner(request, _zoolander_path, _verbose):
            device_type = request["serial_number_index"]["device_type"]
            model_name = next(iter(device_type.values()))
            attempted_models.append(model_name)
            if model_name == "M450":
                return {"readerView": {"deviceType": "M450"}}
            raise terminal_device_types.DeviceNotFound()

        device_type = terminal_device_types.lookup_serial(
            "713-201-363",
            Path("/tmp/zoolander"),
            [
                ("verifone_hardware", "P400"),
                ("verifone_third_party_hardware", "V660P"),
                ("verifone_third_party_hardware", "M450"),
                ("verifone_third_party_hardware", "P630"),
            ],
            runner=runner,
        )

        self.assertEqual(device_type, "M450")
        self.assertEqual(attempted_models, ["P400", "V660P", "M450"])

    def test_reports_not_found_after_all_verifone_models(self):
        def runner(_request, _zoolander_path, _verbose):
            raise terminal_device_types.DeviceNotFound()

        with self.assertRaises(terminal_device_types.DeviceNotFound):
            terminal_device_types.lookup_serial(
                "713-201-363",
                Path("/tmp/zoolander"),
                [("verifone_hardware", "P400")],
                runner=runner,
            )

    def test_prints_verifone_probe_progress_to_stderr(self):
        def runner(request, _zoolander_path, _verbose):
            model_name = next(
                iter(request["serial_number_index"]["device_type"].values())
            )
            if model_name == "M450":
                return {"readerView": {"deviceType": "M450"}}
            raise terminal_device_types.DeviceNotFound()

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            terminal_device_types.lookup_serial(
                "713-201-363",
                Path("/tmp/zoolander"),
                [
                    ("verifone_hardware", "P400"),
                    ("verifone_third_party_hardware", "M450"),
                ],
                verbose=True,
                progress=True,
                runner=runner,
            )

        self.assertIn("probing 2 Verifone models", stderr.getvalue())
        self.assertIn("[2/2] trying M450", stderr.getvalue())
        self.assertIn("found M450", stderr.getvalue())
        self.assertRegex(
            stderr.getvalue(),
            r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [^\]]+\] \[lookup\]",
        )

    def test_hides_model_probe_progress_without_verbose(self):
        def runner(_request, _zoolander_path, _verbose):
            return {"readerView": {"deviceType": "P400"}}

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            terminal_device_types.lookup_serial(
                "713-201-363",
                Path("/tmp/zoolander"),
                [("verifone_hardware", "P400")],
                progress=True,
                runner=runner,
            )

        self.assertEqual(stderr.getvalue(), "")

    def test_grpc_call_has_a_deadline(self):
        timeout = terminal_device_types.subprocess.TimeoutExpired(
            cmd="sc-grpcurl", timeout=terminal_device_types.GRPC_DEADLINE_SECONDS
        )
        with patch.object(
            terminal_device_types.subprocess, "run", side_effect=timeout
        ) as run:
            with self.assertRaisesRegex(
                terminal_device_types.GrpcCallError,
                "timed out after 10 seconds",
            ):
                terminal_device_types.run_load_device_view(
                    {"device_id_index": {"device_id": "ds_example"}},
                    Path("/tmp/zoolander"),
                )

        command = run.call_args.args[0]
        self.assertEqual(
            command[command.index("-max-time") + 1],
            str(terminal_device_types.GRPC_DEADLINE_SECONDS),
        )
        self.assertEqual(
            run.call_args.kwargs["timeout"],
            terminal_device_types.GRPC_DEADLINE_SECONDS
            + terminal_device_types.PROCESS_TIMEOUT_GRACE_SECONDS,
        )

    def test_retries_unavailable_with_backoff(self):
        unavailable = terminal_device_types.subprocess.CompletedProcess(
            args=["sc-grpcurl"],
            returncode=1,
            stdout="",
            stderr="ERROR:\n  Code: Unavailable\n  Message:",
        )
        success = terminal_device_types.subprocess.CompletedProcess(
            args=["sc-grpcurl"],
            returncode=0,
            stdout='{"readerView":{"deviceType":"M450"}}',
            stderr="",
        )
        stderr = io.StringIO()

        with patch.object(
            terminal_device_types.subprocess,
            "run",
            side_effect=[unavailable, unavailable, success],
        ) as run, patch.object(terminal_device_types.time, "sleep") as sleep:
            with redirect_stderr(stderr):
                response = terminal_device_types.run_load_device_view(
                    {
                        "serial_number_index": {
                            "serial_number": "713-201-363",
                            "device_type": {
                                "verifone_third_party_hardware": "M450"
                            },
                        }
                    },
                    Path("/tmp/zoolander"),
                )

        self.assertEqual(response["readerView"]["deviceType"], "M450")
        self.assertEqual(run.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(1.0), call(2.0)])
        self.assertIn("713-201-363: Unavailable on attempt 1/3", stderr.getvalue())
        self.assertIn("retrying in 2s", stderr.getvalue())

    def test_grpc_errors_include_the_serial_number(self):
        def runner(_request, _zoolander_path, _verbose):
            raise terminal_device_types.GrpcCallError("request timed out")

        with self.assertRaisesRegex(
            terminal_device_types.GrpcCallError,
            "713-201-363: request timed out",
        ):
            terminal_device_types.lookup_serial(
                "713-201-363",
                Path("/tmp/zoolander"),
                [("verifone_hardware", "P400")],
                runner=runner,
            )

    def test_looks_up_distinct_serials_in_parallel_and_preserves_results(self):
        barrier = Barrier(2, timeout=1)
        calls = []

        def lookup(serial, _zoolander_path, _models, **_kwargs):
            calls.append(serial)
            barrier.wait()
            return f"TYPE_{serial}"

        with patch.object(terminal_device_types, "lookup_serial", side_effect=lookup):
            results = terminal_device_types.lookup_serials(
                ["serial-a", "serial-b", "serial-a"],
                Path("/tmp/zoolander"),
                [],
                jobs=2,
            )

        self.assertCountEqual(calls, ["serial-a", "serial-b"])
        self.assertEqual(
            results,
            {
                "serial-a": "TYPE_serial-a",
                "serial-b": "TYPE_serial-b",
            },
        )

    def test_reports_completed_serial_count(self):
        stderr = io.StringIO()

        with patch.object(
            terminal_device_types,
            "lookup_serial",
            side_effect=lambda serial, *_args, **_kwargs: f"TYPE_{serial}",
        ):
            with redirect_stderr(stderr):
                terminal_device_types.lookup_serials(
                    ["serial-a", "serial-b", "serial-c"],
                    Path("/tmp/zoolander"),
                    [],
                    jobs=2,
                    progress=True,
                )

        output = stderr.getvalue()
        self.assertIn("1/3 serials completed; 2 remaining", output)
        self.assertIn("2/3 serials completed; 1 remaining", output)
        self.assertIn("3/3 serials completed; 0 remaining", output)

    def test_rejects_nonpositive_job_count(self):
        with self.assertRaisesRegex(argparse.ArgumentTypeError, "at least 1"):
            terminal_device_types.positive_int("0")

    def test_parses_pasted_lists(self):
        self.assertEqual(
            terminal_device_types.parse_serial_text(
                "713-201-363, 552-298-933\nSTR7012345"
            ),
            ["713-201-363", "552-298-933", "STR7012345"],
        )


if __name__ == "__main__":
    unittest.main()
