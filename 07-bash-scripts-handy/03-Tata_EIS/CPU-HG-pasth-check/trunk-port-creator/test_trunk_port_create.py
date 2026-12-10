from __future__ import annotations

import argparse
import contextlib
import io
import importlib.util
import json
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT_PATH = Path(__file__).with_name("trunk-port-create.py")


def load_module() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("trunk_port_create", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


TPC = load_module()


class FakeOpenStack:
    """Minimal stand-in for the openstack CLI, recording every call."""

    def __init__(self, existing_vlans=None, networks=None, fail_on=None) -> None:
        self.existing_vlans = existing_vlans or {}  # vlan -> [(uuid, name)]
        self.networks = {"parent-net": "uuid-parent-net"} if networks is None else networks
        self.non_provider: set[str] = set()
        self.trunks: dict[str, dict] = {}
        self.ports: dict[str, dict] = {}
        self.fail_on = fail_on or ""  # substring of a command to fail
        self.calls: list[list[str]] = []
        self.counter = 0

    def _id(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}-{self.counter}"

    def __call__(self, args, **_kwargs):
        args = list(args)
        self.calls.append(args)
        line = " ".join(args)
        if self.fail_on and self.fail_on in line:
            return TPC.CommandResult(tuple(args), 1, "", "boom")
        ok = lambda payload: TPC.CommandResult(tuple(args), 0, json.dumps(payload), "")
        if args[1:3] == ["network", "list"]:
            vlan = int(args[args.index("--provider-segment") + 1])
            return ok([{"ID": u, "Name": n} for u, n in self.existing_vlans.get(vlan, [])])
        if args[1:3] == ["network", "show"]:
            key = args[3]
            for name, uuid in self.networks.items():
                if key in (name, uuid):
                    if name in self.non_provider:
                        return ok({"id": uuid, "name": name,
                                   "provider:physical_network": None})
                    return ok({"id": uuid, "name": name,
                               "provider:physical_network": "physnet1"})
            return TPC.CommandResult(tuple(args), 1, "", "No Network found")
        if args[1:4] == ["network", "trunk", "show"]:
            for trunk in self.trunks.values():
                if args[4] in (trunk["name"], trunk["id"]):
                    return ok(trunk)
            return TPC.CommandResult(tuple(args), 1, "", "No Trunk found")
        if args[1:4] == ["network", "trunk", "list"]:
            return ok([{"ID": x["id"], "Name": x["name"], "Status": x.get("status", "ACTIVE")}
                       for x in self.trunks.values()])
        if args[1:3] == ["port", "show"]:
            if args[3] in self.ports:
                return ok(self.ports[args[3]])
            return TPC.CommandResult(tuple(args), 1, "", "No Port found")
        if args[1:3] == ["network", "create"]:
            return ok({"id": self._id("net"), "name": args[-3]})
        if args[1:3] == ["port", "create"]:
            mac = (
                args[args.index("--mac-address") + 1]
                if "--mac-address" in args
                else "fa:16:3e:00:00:01"
            )
            return ok({"id": self._id("port"), "mac_address": mac})
        if args[1:4] == ["network", "trunk", "create"]:
            return ok({"id": self._id("trunk")})
        raise AssertionError(f"unexpected command: {line}")

    def calls_matching(self, *words: str) -> list[list[str]]:
        """Calls whose openstack sub-command words equal/contain ``words``."""
        return [c for c in self.calls if all(w in c for w in words)]

    def net_creates(self) -> list[list[str]]:
        return [c for c in self.calls if c[1:3] == ["network", "create"]]


def run(args: list[str], fake: FakeOpenStack):
    parser = TPC.build_parser()
    arguments = parser.parse_args(args)
    with patch.object(TPC, "run_command", fake):
        return TPC.run_workflow(arguments)


def section(reports, title):
    return dict(reports)[title]


class ParsingTests(unittest.TestCase):
    def test_single_and_multiple_values(self) -> None:
        self.assertEqual(TPC.parse_vlan_ids("100"), [100])
        self.assertEqual(TPC.parse_vlan_ids(" 100, 200 ,300"), [100, 200, 300])
        self.assertEqual(TPC.parse_net_names("a"), ["a"])
        self.assertEqual(TPC.parse_net_names("a, b"), ["a", "b"])

    def test_rejects_bad_vlans(self) -> None:
        for bad in ("abc", "0", "4095", "100,100", ",", ""):
            with self.assertRaises(argparse.ArgumentTypeError, msg=bad):
                TPC.parse_vlan_ids(bad)

    def test_count_mismatch_is_parser_error(self) -> None:
        parser = TPC.build_parser()
        arguments = parser.parse_args(
            ["--vlans", "1,2", "--net-names", "a", "--parent-network", "p"]
        )
        with self.assertRaises(SystemExit):
            TPC.validate_arguments(parser, arguments)

    def test_unique_suffix_is_four_digits_and_unique(self) -> None:
        used: set[str] = set()
        values = [TPC.unique_suffix(used) for _ in range(500)]
        self.assertEqual(len(set(values)), 500)
        self.assertTrue(all(re.fullmatch(r"[1-9]\d{3}", v) for v in values))


class WorkflowTests(unittest.TestCase):
    BASE = ["--parent-network", "parent-net"]

    def test_creates_everything_for_new_vlans(self) -> None:
        fake = FakeOpenStack()
        reports, failed = run(["--vlans", "100,200", "--net-names", "n1,n2", *self.BASE], fake)
        self.assertFalse(failed)
        # one parent port + one sub-port per VLAN, one trunk per VLAN
        self.assertEqual(len(fake.calls_matching("port", "create")), 3)
        self.assertEqual(len(fake.calls_matching("trunk", "create")), 2)
        self.assertEqual(len(fake.net_creates()), 2)
        parent = fake.calls_matching("port", "create")[0]
        for flag in ("--no-fixed-ip", "--no-security-group", "--disable-port-security"):
            self.assertIn(flag, parent)
        self.assertNotIn("--mac-address", parent)
        for sub in fake.calls_matching("--mac-address"):
            self.assertEqual(sub[sub.index("--mac-address") + 1], "fa:16:3e:00:00:01")
        trunk = fake.calls_matching("trunk", "create")[0]
        self.assertEqual(trunk[trunk.index("--subport") + 1].split(",")[1:],
                         ["segmentation-type=vlan", "segmentation-id=100"])
        pid = re.search(r"parent-port-(\d{4})$", fake.calls_matching("port", "create")[0][-3]).group(1)
        self.assertEqual(trunk[-3], f"trunk-port-{pid}")
        self.assertEqual([r.name for r in section(reports, "SUB-PORTS")], [f"vlan-subport-{pid}"] * 2)

    def test_existing_vlan_skips_network_but_continues(self) -> None:
        fake = FakeOpenStack(existing_vlans={100: [("uuid-x", "other-name")]})
        reports, failed = run(["--vlans", "100,200", "--net-names", "n1,n2", *self.BASE], fake)
        self.assertFalse(failed)
        self.assertEqual(len(fake.net_creates()), 1)
        row = section(reports, "VLAN PROVIDER NETWORKS")[0]
        self.assertEqual(row.status, "WARN")
        self.assertIn("already present", row.output)
        self.assertIn("other-name", row.output)
        self.assertIn("uuid-x", row.output)
        self.assertEqual(len(section(reports, "TRUNKS")), 2)

    def test_parent_network_by_uuid(self) -> None:
        fake = FakeOpenStack()
        _, failed = run(
            ["--vlans", "100", "--net-names", "n1", "--parent-network",
             "uuid-parent-net"], fake)
        self.assertFalse(failed)

    def test_missing_parent_network_aborts_before_changes(self) -> None:
        fake = FakeOpenStack(networks={})
        reports, failed = run(["--vlans", "100", "--net-names", "n1", *self.BASE], fake)
        self.assertTrue(failed)
        self.assertEqual(section(reports, "PARENT NETWORK")[0].status, "FAIL")
        self.assertFalse(fake.calls_matching("create"))

    def test_new_network_uses_parent_physical_network(self) -> None:
        fake = FakeOpenStack()
        run(["--vlans", "100", "--net-names", "n1", *self.BASE], fake)
        create = fake.net_creates()[0]
        self.assertEqual(create[create.index("--provider-physical-network") + 1], "physnet1")

    def test_non_provider_parent_aborts_before_changes(self) -> None:
        fake = FakeOpenStack()
        fake.non_provider.add("parent-net")
        reports, failed = run(["--vlans", "100", "--net-names", "n1", *self.BASE], fake)
        self.assertTrue(failed)
        self.assertIn("no provider network found", section(reports, "PARENT NETWORK")[0].output)
        self.assertFalse(fake.calls_matching("create"))

    def test_parent_port_created_before_any_trunk(self) -> None:
        fake = FakeOpenStack()
        run(["--vlans", "100,200", "--net-names", "n1,n2", *self.BASE], fake)
        first_trunk = next(i for i, c in enumerate(fake.calls) if c[1:4] == ["network", "trunk", "create"])
        first_port = next(i for i, c in enumerate(fake.calls) if c[1:3] == ["port", "create"])
        self.assertLess(first_port, first_trunk)
        self.assertIn("parent-port", fake.calls[first_port][-3])

    def test_failure_on_one_vlan_does_not_stop_others(self) -> None:
        fake = FakeOpenStack(fail_on="--provider-segment 100 n1")
        reports, failed = run(["--vlans", "100,200", "--net-names", "n1,n2", *self.BASE], fake)
        self.assertTrue(failed)
        nets = section(reports, "VLAN PROVIDER NETWORKS")
        self.assertEqual([r.status for r in nets], ["FAIL", "OK"])
        trunks = section(reports, "TRUNKS")
        self.assertEqual([r.status for r in trunks], ["WARN", "OK"])

    def test_trunk_failure_reported(self) -> None:
        fake = FakeOpenStack(fail_on="trunk create")
        reports, failed = run(["--vlans", "100", "--net-names", "n1", *self.BASE], fake)
        self.assertTrue(failed)
        self.assertEqual(section(reports, "TRUNKS")[0].status, "FAIL")

    def test_parent_port_failure_aborts(self) -> None:
        fake = FakeOpenStack(fail_on="parent-port")
        reports, failed = run(["--vlans", "100", "--net-names", "n1", *self.BASE], fake)
        self.assertTrue(failed)
        self.assertFalse(fake.net_creates())
        self.assertEqual(section(reports, "PARENT PORT")[0].status, "FAIL")


class ProviderPhysicalTests(unittest.TestCase):
    def test_label_filters_lookup_and_is_used_for_create(self) -> None:
        fake = FakeOpenStack()
        run(["--vlans", "100", "--net-names", "n1", "--parent-network", "parent-net",
             "--provider-physical", "vmnet2"], fake)
        lookup = fake.calls_matching("list")[0]
        self.assertEqual(lookup[lookup.index("--provider-physical-network") + 1], "vmnet2")
        create = fake.net_creates()[0]
        self.assertEqual(create[create.index("--provider-physical-network") + 1], "vmnet2")

    def test_without_label_lookup_is_unfiltered_and_create_uses_parent(self) -> None:
        fake = FakeOpenStack()
        run(["--vlans", "100", "--net-names", "n1", "--parent-network", "parent-net"], fake)
        self.assertNotIn("--provider-physical-network", fake.calls_matching("list")[0])
        create = fake.net_creates()[0]
        self.assertEqual(create[create.index("--provider-physical-network") + 1], "physnet1")


def parse_quiet(args):
    parser = TPC.build_parser()
    arguments = parser.parse_args(args)
    with contextlib.redirect_stderr(io.StringIO()):
        TPC.validate_arguments(parser, arguments)
    return arguments


class TrunkQueryTests(unittest.TestCase):
    def make_fake(self, sub_ports=None) -> FakeOpenStack:
        fake = FakeOpenStack(networks={"parent-net": "uuid-parent-net", "vlan-a": "uuid-a", "vlan-b": "uuid-b"})
        fake.ports = {
            "p-parent": {"name": "parent-port-1", "network_id": "uuid-parent-net"},
            "p-s1": {"name": "vlan-subport-1", "network_id": "uuid-a"},
            "p-s2": {"name": "vlan-subport-2", "network_id": "uuid-b"},
        }
        fake.trunks = {"t": {
            "id": "trunk-uuid", "name": "trunk-port-1", "port_id": "p-parent", "status": "ACTIVE",
            "sub_ports": sub_ports if sub_ports is not None else [
                {"port_id": "p-s2", "segmentation_id": 200, "segmentation_type": "vlan"},
                {"port_id": "p-s1", "segmentation_id": 100, "segmentation_type": "vlan"},
            ]}}
        return fake

    def query(self, fake, ident="trunk-port-1"):
        with patch.object(TPC, "run_command", fake):
            return TPC.query_trunk(ident)

    def test_lists_vlan_port_and_network_sorted(self) -> None:
        fake = self.make_fake()
        trunk_rows, rows, failed = self.query(fake)
        self.assertFalse(failed)
        self.assertEqual([(r.vlan, r.port_name, r.network_name) for r in rows],
                         [("100", "vlan-subport-1", "vlan-a"), ("200", "vlan-subport-2", "vlan-b")])
        self.assertIn("parent-port-1", trunk_rows[0].output)
        self.assertIn("parent-net", trunk_rows[0].output)
        # strictly read-only
        self.assertTrue(all(c[1] in ("network", "port") and "create" not in c for c in fake.calls))

    def test_lookup_by_uuid(self) -> None:
        _, rows, failed = self.query(self.make_fake(), "trunk-uuid")
        self.assertFalse(failed)
        self.assertEqual(len(rows), 2)

    def test_string_formatted_sub_ports(self) -> None:
        raw = ("port_id='p-s1', segmentation_id='100', segmentation_type='vlan'\n"
               "port_id='p-s2', segmentation_id='200', segmentation_type='vlan'")
        self.assertEqual(TPC.parse_trunk_subports(raw), [("p-s1", "100"), ("p-s2", "200")])
        _, rows, _ = self.query(self.make_fake(sub_ports=raw))
        self.assertEqual([r.vlan for r in rows], ["100", "200"])

    def test_unknown_trunk_fails(self) -> None:
        trunk_rows, rows, failed = self.query(self.make_fake(), "nope")
        self.assertTrue(failed)
        self.assertEqual(trunk_rows[0].status, "FAIL")
        self.assertEqual(rows, [])

    def test_subport_lookup_failure_is_reported(self) -> None:
        fake = self.make_fake()
        del fake.ports["p-s1"]
        _, rows, failed = self.query(fake)
        self.assertTrue(failed)
        self.assertEqual([r.status for r in rows], ["FAIL", "OK"])

    def test_no_subports_warns(self) -> None:
        trunk_rows, rows, failed = self.query(self.make_fake(sub_ports=[]))
        self.assertFalse(failed)
        self.assertEqual(trunk_rows[1].status, "WARN")

    def test_main_trunk_mode_exit_codes(self) -> None:
        for ident, expected in (("trunk-port-1", 0), ("nope", 1)):
            with patch.object(TPC, "run_command", self.make_fake()), patch.object(
                TPC, "preflight", return_value=[]
            ), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(TPC.main(["--trunk-port", ident]), expected)

    def test_trunk_port_cannot_combine_with_create_options(self) -> None:
        for extra in (["--vlans", "100"], ["--parent-network", "p"],
                      ["--provider-physical", "x"], ["--dry-run"]):
            with self.assertRaises(SystemExit, msg=str(extra)):
                parse_quiet(["--trunk-port", "t", *extra])

    def test_create_mode_still_requires_core_options(self) -> None:
        with self.assertRaises(SystemExit):
            parse_quiet(["--vlans", "100", "--net-names", "a"])
        with self.assertRaises(SystemExit):
            parse_quiet([])
        parse_quiet(["--vlans", "100", "--net-names", "a", "--parent-network", "p"])


class ListTrunkTests(unittest.TestCase):
    def fake_with_trunks(self) -> FakeOpenStack:
        fake = FakeOpenStack()
        fake.trunks = {
            "b": {"id": "id-b", "name": "trunk-b", "status": "DOWN"},
            "a": {"id": "id-a", "name": "trunk-a", "status": "ACTIVE"},
        }
        return fake

    def test_lists_sorted_with_ids_and_status(self) -> None:
        fake = self.fake_with_trunks()
        with patch.object(TPC, "run_command", fake):
            rows, error = TPC.list_trunks()
        self.assertIsNone(error)
        self.assertEqual([(r.name, r.trunk_id, r.status) for r in rows],
                         [("trunk-a", "id-a", "ACTIVE"), ("trunk-b", "id-b", "DOWN")])
        self.assertEqual(len(fake.calls), 1)  # one read-only call

    def test_error_is_reported(self) -> None:
        fake = FakeOpenStack(fail_on="trunk list")
        with patch.object(TPC, "run_command", fake):
            rows, error = TPC.list_trunks()
        self.assertEqual(rows, [])
        self.assertIn("boom", error)

    def run_main(self, fake) -> tuple[int, str]:
        out = io.StringIO()
        with patch.object(TPC, "run_command", fake), patch.object(
            TPC, "preflight", return_value=[]
        ), contextlib.redirect_stdout(out):
            code = TPC.main(["--list-trunk"])
        return code, out.getvalue()

    def test_main_exit_codes_and_output(self) -> None:
        code, text = self.run_main(self.fake_with_trunks())
        self.assertEqual(code, 0)
        for needle in ("TRUNK PORTS (2)", "trunk-a", "id-b", "ACTIVE", "DOWN"):
            self.assertIn(needle, text)
        self.assertEqual(self.run_main(FakeOpenStack(fail_on="trunk list"))[0], 1)
        code, text = self.run_main(FakeOpenStack())
        self.assertEqual(code, 0)
        self.assertIn("no trunks found", text)

    def test_conflicts(self) -> None:
        for extra in (["--vlans", "100"], ["--parent-network", "p"],
                      ["--provider-physical", "x"], ["--dry-run"], ["--trunk-port", "t"]):
            with self.assertRaises(SystemExit, msg=str(extra)):
                parse_quiet(["--list-trunk", *extra])


class DryRunTests(unittest.TestCase):
    ARGS = ["--vlans", "100,200", "--net-names", "n1,n2",
            "--parent-network", "parent-net", "--dry-run"]

    def test_dry_run_executes_no_mutating_command(self) -> None:
        fake = FakeOpenStack(existing_vlans={100: [("uuid-x", "legacy")]})
        reports, failed = run(self.ARGS, fake)
        self.assertFalse(failed)
        self.assertFalse(
            [c for c in fake.calls if c[1] == "port" or c[1:3] in (["network", "create"], ["network", "trunk"])]
        )
        # only read-only calls ran
        self.assertTrue(all(c[1:3] in (["network", "list"], ["network", "show"]) for c in fake.calls))

    def test_dry_run_reports_planned_commands_as_info(self) -> None:
        reports, _ = run(self.ARGS, FakeOpenStack(existing_vlans={100: [("uuid-x", "legacy")]}))
        self.assertEqual(section(reports, "PARENT PORT")[0].status, "INFO")
        self.assertIn("openstack port create", section(reports, "PARENT PORT")[0].output)
        self.assertIn("<PARENT_PORT_MAC>", section(reports, "SUB-PORTS")[0].output)
        self.assertEqual([r.status for r in section(reports, "VLAN PROVIDER NETWORKS")], ["WARN", "INFO"])
        trunks = section(reports, "TRUNKS")
        self.assertEqual(len(trunks), 2)
        self.assertIn("segmentation-id=100", trunks[0].output)
        self.assertIn("openstack network trunk create", trunks[1].output)

    def test_dry_run_missing_parent_still_fails(self) -> None:
        reports, failed = run(self.ARGS, FakeOpenStack(networks={}))
        self.assertTrue(failed)
        self.assertIn("no provider network found", section(reports, "PARENT NETWORK")[0].output)

    def test_dry_run_flag_does_not_leak_into_next_run(self) -> None:
        run(self.ARGS, FakeOpenStack())
        fake = FakeOpenStack()
        run(["--vlans", "100", "--net-names", "n1", "--parent-network", "parent-net"], fake)
        self.assertTrue(fake.calls_matching("trunk", "create"))


class RunCommandTests(unittest.TestCase):
    def test_missing_binary_returns_127(self) -> None:
        res = TPC.run_command(["definitely-not-a-real-binary-xyz"])
        self.assertEqual(res.returncode, 127)

    def test_preflight_flags_missing_credentials(self) -> None:
        with patch.dict("os.environ", {}, clear=True), patch.object(
            TPC.shutil, "which", return_value=None
        ):
            rows = TPC.preflight()
        self.assertEqual([r.status for r in rows], ["FAIL", "FAIL"])


if __name__ == "__main__":
    unittest.main()
