from __future__ import annotations

import argparse
import contextlib
import io
import importlib.util
import itertools
import json
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT_PATH = Path(__file__).with_name("trunk-port-create-v2.py")


def load_module() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("trunk_port_create_v2", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


TPC = load_module()
PARENT_MAC = "fa:16:3e:00:00:01"


class FakeOpenStack:
    """Stateful stand-in for the openstack CLI; records every call.

    ``fail_on``    - substring of a command line that makes it exit 1 (no effect).
    ``timeout_on`` - substring of a command line that is applied but reports a
                     client timeout (rc 124), like a slow Neutron.
    """

    def __init__(self, existing_vlans=None, networks=None, fail_on=None, timeout_on=None) -> None:
        self.nets: dict[str, dict] = {}  # uuid -> {name, vlan, physnet}
        base = {"parent-net": "uuid-parent-net"} if networks is None else networks
        for name, uuid in base.items():
            self.nets[uuid] = {"name": name, "vlan": None, "physnet": "physnet1"}
        for vlan, items in (existing_vlans or {}).items():
            for uuid, name in items:
                self.nets[uuid] = {"name": name, "vlan": vlan, "physnet": "physnet1"}
        self.created_nets: list[str] = []
        self.ports: dict[str, dict] = {}
        self.trunks: dict[str, dict] = {}
        self.fail_on = fail_on or ""
        self.timeout_on = timeout_on or ""
        self.calls: list[list[str]] = []
        self.deleted: list[str] = []
        self.counter = 0

    @property
    def non_provider(self) -> set[str]:
        return _NonProvider(self)

    def _id(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}-{self.counter}"

    def _find(self, table: dict, key: str):
        for k, rec in table.items():
            if key in (k, rec.get("id"), rec.get("name")):
                return k, rec
        return None, None

    def __call__(self, args, **_kwargs):
        args = list(args)
        self.calls.append(args)
        line = " ".join(args)
        if self.fail_on and self.fail_on in line:
            return TPC.CommandResult(tuple(args), 1, "", "boom")
        code, payload = self._dispatch(args, line)
        if code != 0:
            return TPC.CommandResult(tuple(args), code, "", payload)
        if self.timeout_on and self.timeout_on in line:
            return TPC.CommandResult(tuple(args), 124, "", "", timed_out=True)
        return TPC.CommandResult(tuple(args), 0, json.dumps(payload) if payload is not None else "", "")

    def _dispatch(self, args, line):
        sub = args[1:]
        if sub[:2] == ["network", "list"]:
            rows = list(self.nets.items())
            if "--provider-segment" in sub:
                vlan = int(sub[sub.index("--provider-segment") + 1])
                rows = [r for r in rows if r[1]["vlan"] == vlan]
                if "--provider-physical-network" in sub:
                    phys = sub[sub.index("--provider-physical-network") + 1]
                    rows = [r for r in rows if r[1]["physnet"] == phys]
            if "--name" in sub:
                rows = [r for r in rows if r[1]["name"] == sub[sub.index("--name") + 1]]
            return 0, [{"ID": u, "Name": n["name"]} for u, n in rows]
        if sub[:2] == ["network", "show"]:
            uuid, rec = self._find(self.nets, sub[2])
            if rec is None:
                return 1, "No Network found"
            return 0, {"id": uuid, "name": rec["name"],
                       "provider:physical_network": rec["physnet"]}
        if sub[:2] == ["network", "create"]:
            uuid = self._id("net")
            self.nets[uuid] = {
                "name": sub[-3],
                "vlan": int(sub[sub.index("--provider-segment") + 1]),
                "physnet": sub[sub.index("--provider-physical-network") + 1],
            }
            self.created_nets.append(uuid)
            return 0, {"id": uuid, "name": sub[-3]}
        if sub[:2] == ["network", "delete"]:
            self.nets.pop(sub[2], None)
            self.deleted.append(sub[2])
            return 0, None
        if sub[:2] == ["port", "list"]:
            name = sub[sub.index("--name") + 1]
            return 0, [{"ID": k} for k, p in self.ports.items() if p.get("name") == name]
        if sub[:2] == ["port", "show"]:
            _, rec = self._find(self.ports, sub[2])
            return (0, rec) if rec is not None else (1, "No Port found")
        if sub[:2] == ["port", "create"]:
            uuid = self._id("port")
            mac = sub[sub.index("--mac-address") + 1] if "--mac-address" in sub else PARENT_MAC
            net = sub[sub.index("--network") + 1]
            self.ports[uuid] = {"id": uuid, "name": sub[-3], "mac_address": mac, "network_id": net}
            return 0, self.ports[uuid]
        if sub[:2] == ["port", "delete"]:
            self.ports.pop(sub[2], None)
            self.deleted.append(sub[2])
            return 0, None
        if sub[:3] == ["network", "trunk", "set"]:
            # openstack network trunk set --subport port=P,segmentation-type=T,segmentation-id=N <trunk>
            _, trunk = self._find(self.trunks, sub[-1])
            if trunk is None:
                return 1, "No Trunk found"
            spec = dict(kv.split("=", 1) for kv in sub[sub.index("--subport") + 1].split(","))
            seg = int(spec["segmentation-id"])
            if any(int(s["segmentation_id"]) == seg for s in trunk["sub_ports"]):
                return 1, "segmentation id already in use"
            trunk["sub_ports"].append(
                {"port_id": spec["port"], "segmentation_id": seg,
                 "segmentation_type": spec["segmentation-type"]}
            )
            return 0, None
        if sub[:3] == ["network", "subport", "list"]:
            # openstack network subport list --trunk <trunk>
            _, trunk = self._find(self.trunks, sub[sub.index("--trunk") + 1])
            if trunk is None:
                return 1, "No Trunk found"
            return 0, [{"Port": s["port_id"], "Segmentation Type": s["segmentation_type"],
                        "Segmentation ID": s["segmentation_id"]} for s in trunk["sub_ports"]]
        if sub[:3] == ["network", "trunk", "show"]:
            _, trunk = self._find(self.trunks, sub[3])
            return (0, trunk) if trunk is not None else (1, "No Trunk found")
        if sub[:3] == ["network", "trunk", "list"]:
            return 0, [{"ID": t["id"], "Name": t["name"], "Status": t.get("status", "ACTIVE")}
                       for t in self.trunks.values()]
        if sub[:3] == ["network", "trunk", "create"]:
            uuid = self._id("trunk")
            self.trunks[uuid] = {"id": uuid, "name": sub[-3], "status": "ACTIVE",
                                 "port_id": sub[sub.index("--parent-port") + 1], "sub_ports": []}
            return 0, {"id": uuid}
        if sub[:3] == ["network", "trunk", "delete"]:
            self.trunks.pop(sub[3], None)
            self.deleted.append(sub[3])
            return 0, None
        raise AssertionError(f"unexpected command: {line}")

    def calls_matching(self, *words: str) -> list[list[str]]:
        return [c for c in self.calls if all(w in c for w in words)]

    def net_creates(self) -> list[list[str]]:
        return [c for c in self.calls if c[1:3] == ["network", "create"]]

    def mutating_calls(self) -> list[list[str]]:
        words = ("create", "delete", "set")
        return [c for c in self.calls if any(w in c[1:5] for w in words)]


class _NonProvider(set):
    """fake.non_provider.add(name) turns that network into a non-provider one."""

    def __init__(self, fake: FakeOpenStack) -> None:
        super().__init__()
        self._fake = fake

    def add(self, name: str) -> None:
        for rec in self._fake.nets.values():
            if rec["name"] == name:
                rec["physnet"] = None


def subport_spec(call: list[str]) -> dict[str, str]:
    """Parse the --subport value of a 'network trunk set' call."""
    return dict(kv.split("=", 1) for kv in call[call.index("--subport") + 1].split(","))


def run(args: list[str], fake: FakeOpenStack):
    parser = TPC.build_parser()
    arguments = parser.parse_args(args)
    with patch.object(TPC, "run_command", fake):
        return TPC.run_workflow(arguments)


def run_add(args: list[str], fake: FakeOpenStack):
    parser = TPC.build_parser()
    arguments = parser.parse_args(args)
    TPC.validate_arguments(parser, arguments)
    with patch.object(TPC, "run_command", fake):
        return TPC.add_vlans_to_trunk(arguments)


def section(reports, title):
    return dict(reports)[title]


def run_id_of(fake: FakeOpenStack) -> str:
    port = [p for p in fake.ports.values() if "parent-port" in p["name"]][-1]  # newest
    return re.search(r"parent-port-(\d{4})$", port["name"]).group(1)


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
        self.assertEqual(len(fake.calls_matching("port", "create")), 3)  # parent + 2 sub-ports
        self.assertEqual(len(fake.net_creates()), 2)
        parent = fake.calls_matching("port", "create")[0]
        for flag in ("--no-fixed-ip", "--no-security-group", "--disable-port-security"):
            self.assertIn(flag, parent)
        self.assertNotIn("--mac-address", parent)
        for sub in fake.calls_matching("--mac-address"):
            self.assertEqual(sub[sub.index("--mac-address") + 1], PARENT_MAC)
        rid = run_id_of(fake)
        self.assertEqual(
            sorted(r.name for r in section(reports, "SUB-PORTS")),
            [f"vlan-subport-100-{rid}", f"vlan-subport-200-{rid}"],
        )
        self.assertEqual([r.name for r in section(reports, "TRUNKS")], [f"trunk-port-{rid}"])

    def test_existing_vlan_skips_network_but_continues(self) -> None:
        fake = FakeOpenStack(existing_vlans={100: [("uuid-x", "other-name")]})
        reports, failed = run(["--vlans", "100,200", "--net-names", "n1,n2", *self.BASE], fake)
        self.assertFalse(failed)
        self.assertEqual(len(fake.net_creates()), 1)
        row = section(reports, "VLAN PROVIDER NETWORKS")[0]
        self.assertEqual(row.status, "WARN")
        for needle in ("already present", "other-name", "uuid-x"):
            self.assertIn(needle, row.output)
        self.assertEqual([r.status for r in section(reports, "SUB-PORTS")], ["OK", "OK"])

    def test_parent_network_by_uuid(self) -> None:
        _, failed = run(["--vlans", "100", "--net-names", "n1", "--parent-network", "uuid-parent-net"],
                        FakeOpenStack())
        self.assertFalse(failed)

    def test_missing_parent_network_aborts_before_changes(self) -> None:
        fake = FakeOpenStack(networks={})
        reports, failed = run(["--vlans", "100", "--net-names", "n1", *self.BASE], fake)
        self.assertTrue(failed)
        self.assertEqual(section(reports, "PARENT NETWORK")[0].status, "FAIL")
        self.assertFalse(fake.mutating_calls())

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
        self.assertFalse(fake.mutating_calls())

    def test_parent_port_then_trunk_then_subports_in_order(self) -> None:
        fake = FakeOpenStack()
        run(["--vlans", "100,200", "--net-names", "n1,n2", *self.BASE], fake)
        idx = lambda pred: next(i for i, c in enumerate(fake.calls) if pred(c))
        parent = idx(lambda c: c[1:3] == ["port", "create"])
        trunk = idx(lambda c: c[1:4] == ["network", "trunk", "create"])
        first_add = idx(lambda c: c[1:4] == ["network", "trunk", "set"])
        self.assertLess(parent, trunk)
        self.assertLess(trunk, first_add)

    def test_lookup_failure_on_one_vlan_does_not_stop_others(self) -> None:
        fake = FakeOpenStack(fail_on="--provider-segment 100 n1")
        reports, failed = run(["--vlans", "100,200", "--net-names", "n1,n2", *self.BASE], fake)
        self.assertTrue(failed)
        self.assertEqual([r.status for r in section(reports, "VLAN PROVIDER NETWORKS")], ["FAIL", "OK"])
        self.assertEqual([r.status for r in section(reports, "SUB-PORTS")], ["WARN", "OK"])
        self.assertEqual(len(next(iter(fake.trunks.values()))["sub_ports"]), 1)  # trunk kept

    def test_trunk_failure_reported(self) -> None:
        fake = FakeOpenStack(fail_on="trunk create")
        reports, failed = run(["--vlans", "100", "--net-names", "n1", *self.BASE], fake)
        self.assertTrue(failed)
        self.assertEqual(section(reports, "TRUNKS")[0].status, "FAIL")
        self.assertFalse(fake.net_creates())  # nothing built on a missing trunk

    def test_parent_port_failure_aborts(self) -> None:
        fake = FakeOpenStack(fail_on="parent-port")
        reports, failed = run(["--vlans", "100", "--net-names", "n1", *self.BASE], fake)
        self.assertTrue(failed)
        self.assertFalse(fake.net_creates())
        self.assertEqual(section(reports, "PARENT PORT")[0].status, "FAIL")


class SingleTrunkTests(unittest.TestCase):
    """Issue 1: one parent port can back only one trunk, so one trunk per run."""

    def test_multi_vlan_run_creates_exactly_one_trunk(self) -> None:
        fake = FakeOpenStack()
        run(["--vlans", "100,200,300", "--net-names", "a,b,c", "--parent-network", "parent-net"], fake)
        self.assertEqual(len(fake.calls_matching("trunk", "create")), 1)
        self.assertNotIn("--subport", fake.calls_matching("trunk", "create")[0])
        (trunk,) = fake.trunks.values()
        self.assertEqual(sorted(s["segmentation_id"] for s in trunk["sub_ports"]), [100, 200, 300])
        self.assertTrue(all(s["segmentation_type"] == "vlan" for s in trunk["sub_ports"]))

    def test_every_vlan_attached_via_subport_add_with_trunk_and_port_ids(self) -> None:
        fake = FakeOpenStack()
        run(["--vlans", "100,200", "--net-names", "a,b", "--parent-network", "parent-net"], fake)
        adds = fake.calls_matching("trunk", "set")
        self.assertEqual(len(adds), 2)
        (trunk_id,) = fake.trunks
        for call in adds:
            self.assertEqual(call[-1], trunk_id)
            self.assertIn(subport_spec(call)["port"], fake.ports)
            self.assertEqual(subport_spec(call)["segmentation-type"], "vlan")
        # the trunk's parent is the parent port, not a sub-port
        self.assertIn("parent-port", fake.ports[fake.trunks[trunk_id]["port_id"]]["name"])

    def test_subport_names_carry_vlan_id_and_are_unique(self) -> None:
        fake = FakeOpenStack()
        run(["--vlans", "100,200", "--net-names", "a,b", "--parent-network", "parent-net"], fake)
        rid = run_id_of(fake)
        names = [p["name"] for p in fake.ports.values() if p["name"].startswith("vlan-subport")]
        self.assertEqual(sorted(names), [f"vlan-subport-100-{rid}", f"vlan-subport-200-{rid}"])


class RollbackTests(unittest.TestCase):
    """Issue 2: failures must not leave orphaned resources."""

    ARGS = ["--parent-network", "parent-net"]

    def test_all_vlans_fail_removes_trunk_parent_port_subport_and_network(self) -> None:
        fake = FakeOpenStack(fail_on="trunk set")
        reports, failed = run(["--vlans", "100", "--net-names", "n1", *self.ARGS], fake)
        self.assertTrue(failed)
        self.assertEqual(fake.ports, {})
        self.assertEqual(fake.trunks, {})
        self.assertEqual(fake.created_nets, [n for n in fake.created_nets if n not in fake.nets])
        rows = section(reports, "ROLLBACK")
        self.assertEqual([r.status for r in rows], ["OK"] * 4)
        self.assertNotIn("CREATED RESOURCES", dict(reports))
        # children before parents: sub-port, network, then trunk, parent port
        kinds = [r.name.split(":")[0] for r in rows]
        self.assertEqual(kinds, ["port", "network", "trunk", "port"])

    def test_partial_failure_keeps_trunk_and_good_vlans(self) -> None:
        fake = FakeOpenStack(fail_on="segmentation-id=100")
        reports, failed = run(["--vlans", "100,200", "--net-names", "n1,n2", *self.ARGS], fake)
        self.assertTrue(failed)
        (trunk,) = fake.trunks.values()
        self.assertEqual([s["segmentation_id"] for s in trunk["sub_ports"]], [200])
        names = sorted(p["name"] for p in fake.ports.values())
        self.assertTrue(any(n.startswith("vlan-subport-200") for n in names))
        self.assertFalse(any(n.startswith("vlan-subport-100") for n in names))
        self.assertEqual([n["name"] for u, n in fake.nets.items() if u in fake.created_nets], ["n2"])
        self.assertEqual([r.status for r in section(reports, "SUB-PORTS")], ["FAIL", "OK"])

    def test_trunk_create_failure_deletes_parent_port(self) -> None:
        fake = FakeOpenStack(fail_on="trunk create")
        reports, _ = run(["--vlans", "100", "--net-names", "n1", *self.ARGS], fake)
        self.assertEqual(fake.ports, {})
        self.assertEqual(section(reports, "ROLLBACK")[0].status, "OK")

    def test_existing_network_is_never_deleted(self) -> None:
        fake = FakeOpenStack(existing_vlans={100: [("uuid-x", "legacy")]}, fail_on="trunk set")
        run(["--vlans", "100", "--net-names", "n1", *self.ARGS], fake)
        self.assertIn("uuid-x", fake.nets)
        self.assertNotIn("uuid-x", fake.deleted)

    def test_only_ledger_uuids_are_deleted(self) -> None:
        fake = FakeOpenStack(fail_on="trunk set")
        fake.ports["pre-existing"] = {"id": "pre-existing", "name": "mine", "mac_address": "x", "network_id": "n"}
        run(["--vlans", "100", "--net-names", "n1", *self.ARGS], fake)
        self.assertIn("pre-existing", fake.ports)
        self.assertNotIn("pre-existing", fake.deleted)

    def test_no_rollback_keeps_resources_and_lists_them(self) -> None:
        fake = FakeOpenStack(fail_on="trunk set")
        reports, failed = run(["--vlans", "100", "--net-names", "n1", *self.ARGS, "--no-rollback"], fake)
        self.assertTrue(failed)
        self.assertFalse(fake.deleted)
        self.assertEqual({r.status for r in section(reports, "ROLLBACK")}, {"WARN"})
        kept = [r.name for r in section(reports, "CREATED RESOURCES")]
        self.assertTrue(any(n.startswith("trunk:") for n in kept))
        self.assertTrue(any(n.startswith("network:") for n in kept))

    def test_failed_rollback_is_reported_and_kept_in_ledger(self) -> None:
        class DeleteFails(FakeOpenStack):
            def __call__(self, args, **kw):
                if args[1:3] == ["port", "delete"]:
                    self.calls.append(list(args))
                    return TPC.CommandResult(tuple(args), 1, "", "cannot delete")
                return super().__call__(args, **kw)

        both = DeleteFails(fail_on="trunk set")
        reports, _ = run(["--vlans", "100", "--net-names", "n1", *self.ARGS], both)
        rows = section(reports, "ROLLBACK")
        self.assertIn("FAIL", [r.status for r in rows])
        self.assertTrue(any("delete manually" in r.output for r in rows))
        self.assertIn("CREATED RESOURCES", dict(reports))

    def test_successful_run_lists_created_resources(self) -> None:
        fake = FakeOpenStack()
        reports, failed = run(["--vlans", "100", "--net-names", "n1", *self.ARGS], fake)
        self.assertFalse(failed)
        self.assertNotIn("ROLLBACK", dict(reports))
        listed = {r.name.split(": ")[1] for r in section(reports, "CREATED RESOURCES")}
        rid = run_id_of(fake)
        self.assertEqual(listed, {f"parent-net-parent-port-{rid}", f"trunk-port-{rid}",
                                  f"vlan-subport-100-{rid}", "n1"})

    def test_timeout_on_trunk_create_adopts_the_trunk(self) -> None:
        fake = FakeOpenStack(timeout_on="trunk create")
        reports, failed = run(["--vlans", "100", "--net-names", "n1", "--parent-network", "parent-net"], fake)
        self.assertFalse(failed)
        self.assertEqual(len(fake.trunks), 1)
        note = next(r for r in section(reports, "CREATED RESOURCES") if r.name.startswith("trunk:"))
        self.assertIn("CLI timed out", note.output)

    def test_timeout_on_port_create_adopts_the_port(self) -> None:
        fake = FakeOpenStack(timeout_on="port create --network uuid-parent-net")
        _, failed = run(["--vlans", "100", "--net-names", "n1", "--parent-network", "parent-net"], fake)
        self.assertFalse(failed)

    def test_timeout_on_network_create_adopts_the_network(self) -> None:
        fake = FakeOpenStack(timeout_on="network create")
        reports, failed = run(["--vlans", "100", "--net-names", "n1", "--parent-network", "parent-net"], fake)
        self.assertFalse(failed)
        self.assertEqual(len(fake.created_nets), 1)

    def test_timeout_on_subport_add_is_reconciled_not_rolled_back(self) -> None:
        fake = FakeOpenStack(timeout_on="trunk set")
        reports, failed = run(["--vlans", "100", "--net-names", "n1", "--parent-network", "parent-net"], fake)
        self.assertFalse(failed)
        self.assertFalse(fake.deleted)
        self.assertEqual(section(reports, "SUB-PORTS")[0].status, "OK")

    def test_unrecoverable_timeout_is_a_failure(self) -> None:
        class Lost(FakeOpenStack):
            def __call__(self, args, **kw):
                if args[1:3] == ["port", "show"]:  # adoption lookup finds nothing
                    self.calls.append(list(args))
                    return TPC.CommandResult(tuple(args), 1, "", "No Port found")
                return super().__call__(args, **kw)
        fake = Lost(timeout_on="port create --network uuid-parent-net")
        reports, failed = run(["--vlans", "100", "--net-names", "n1", "--parent-network", "parent-net"], fake)
        self.assertTrue(failed)
        self.assertIn("may still appear", section(reports, "PARENT PORT")[0].output)


class CollisionTests(unittest.TestCase):
    """Issue 3: names and ambiguous matches are checked before anything is created."""

    BASE = ["--parent-network", "parent-net"]

    def test_run_id_collision_is_redrawn(self) -> None:
        fake = FakeOpenStack()
        fake.ports["old"] = {"id": "old", "name": "parent-net-parent-port-1234",
                             "mac_address": "x", "network_id": "n"}
        with patch.object(TPC.secrets, "randbelow", side_effect=[234, 567]):
            _, failed = run(["--vlans", "100", "--net-names", "n1", *self.BASE], fake)
        self.assertFalse(failed)
        self.assertEqual(run_id_of(fake), "1567")

    def test_trunk_name_collision_is_redrawn(self) -> None:
        fake = FakeOpenStack()
        fake.trunks["t"] = {"id": "t", "name": "trunk-port-1234", "port_id": "p", "sub_ports": []}
        with patch.object(TPC.secrets, "randbelow", side_effect=[234, 567]):
            run(["--vlans", "100", "--net-names", "n1", *self.BASE], fake)
        self.assertIn("trunk-port-1567", [t["name"] for t in fake.trunks.values()])

    def test_run_id_exhaustion_fails_before_any_change(self) -> None:
        fake = FakeOpenStack()
        for i in range(TPC.MAX_ID_ATTEMPTS):
            name = f"parent-net-parent-port-{1000 + i}"
            fake.ports[name] = {"id": name, "name": name, "mac_address": "x", "network_id": "n"}
        counter = itertools.count(0)
        with patch.object(TPC.secrets, "randbelow", side_effect=lambda _limit: next(counter)):
            reports, failed = run(["--vlans", "100", "--net-names", "n1", *self.BASE], fake)
        self.assertTrue(failed)
        self.assertIn("no unused", section(reports, "PARENT PORT")[0].output)
        self.assertFalse(fake.mutating_calls())

    def test_network_name_already_used_fails_that_vlan_only(self) -> None:
        fake = FakeOpenStack(networks={"parent-net": "uuid-parent-net", "n1": "uuid-n1"})
        reports, failed = run(["--vlans", "100,200", "--net-names", "n1,n2", *self.BASE], fake)
        self.assertTrue(failed)
        rows = section(reports, "VLAN PROVIDER NETWORKS")
        self.assertEqual([r.status for r in rows], ["FAIL", "OK"])
        self.assertIn("already exists", rows[0].output)
        self.assertEqual([len(t["sub_ports"]) for t in fake.trunks.values()], [1])

    def test_ambiguous_existing_networks_fail_the_vlan(self) -> None:
        fake = FakeOpenStack(existing_vlans={100: [("u1", "a"), ("u2", "b")]})
        reports, failed = run(["--vlans", "100,200", "--net-names", "n1,n2", *self.BASE], fake)
        self.assertTrue(failed)
        row = section(reports, "VLAN PROVIDER NETWORKS")[0]
        self.assertEqual(row.status, "FAIL")
        for needle in ("2 networks match", "u1", "u2", "--provider-physical"):
            self.assertIn(needle, row.output)
        self.assertEqual([r.status for r in section(reports, "SUB-PORTS")], ["WARN", "OK"])

    def test_name_check_error_is_reported(self) -> None:
        fake = FakeOpenStack(fail_on="port list --name")
        reports, failed = run(["--vlans", "100", "--net-names", "n1", *self.BASE], fake)
        self.assertTrue(failed)
        self.assertIn("name check failed", section(reports, "PARENT PORT")[0].output)
        self.assertFalse(fake.mutating_calls())

    def test_rerun_create_makes_a_new_trunk_but_reuses_vlan_network(self) -> None:
        fake = FakeOpenStack()
        args = ["--vlans", "100", "--net-names", "n1", *self.BASE]
        run(args, fake)
        reports, failed = run(args, fake)
        self.assertFalse(failed)
        self.assertEqual(len(fake.trunks), 2)
        self.assertEqual(len(fake.created_nets), 1)
        self.assertEqual(section(reports, "VLAN PROVIDER NETWORKS")[0].status, "WARN")


class AddVlansTests(unittest.TestCase):
    def make_fake(self, **kwargs) -> FakeOpenStack:
        fake = FakeOpenStack(**kwargs)
        fake.ports["p-parent"] = {"id": "p-parent", "name": "parent-port-1",
                                  "network_id": "uuid-parent-net", "mac_address": "fa:16:3e:aa:bb:cc"}
        fake.trunks["trunk-uuid"] = {
            "id": "trunk-uuid", "name": "trunk-port-1", "port_id": "p-parent", "status": "ACTIVE",
            "sub_ports": [{"port_id": "p-s1", "segmentation_id": 100, "segmentation_type": "vlan"}],
        }
        return fake

    ARGS = ["--trunk-port", "trunk-port-1"]

    def test_adds_new_vlan_skips_bound_one(self) -> None:
        fake = self.make_fake(existing_vlans={100: [("uuid-100", "net-100")]})
        reports, failed = run_add([*self.ARGS, "--vlans", "100,200", "--net-names", "x,n200"], fake)
        self.assertFalse(failed)
        ports = section(reports, "SUB-PORTS")
        self.assertEqual([r.status for r in ports], ["WARN", "OK"])
        self.assertIn("already on trunk", ports[0].output)
        trunk = fake.trunks["trunk-uuid"]
        self.assertEqual(sorted(s["segmentation_id"] for s in trunk["sub_ports"]), [100, 200])
        self.assertEqual(len(fake.calls_matching("trunk", "create")), 0)
        self.assertEqual(len(fake.net_creates()), 1)

    def test_subport_reuses_parent_mac_and_parent_physnet(self) -> None:
        fake = self.make_fake()
        run_add([*self.ARGS, "--vlans", "200", "--net-names", "n200"], fake)
        create = fake.calls_matching("port", "create")[0]
        self.assertEqual(create[create.index("--mac-address") + 1], "fa:16:3e:aa:bb:cc")
        net = fake.net_creates()[0]
        self.assertEqual(net[net.index("--provider-physical-network") + 1], "physnet1")

    def test_add_command_syntax(self) -> None:
        fake = self.make_fake()
        run_add([*self.ARGS, "--vlans", "200", "--net-names", "n200"], fake)
        (add,) = fake.calls_matching("trunk", "set")
        self.assertEqual(add[1:4], ["network", "trunk", "set"])
        spec = subport_spec(add)
        self.assertEqual((spec["segmentation-type"], spec["segmentation-id"]), ("vlan", "200"))
        self.assertTrue(spec["port"])
        self.assertEqual(add[-1], "trunk-uuid")  # <trunk> is the last positional
        self.assertNotIn("-f", add)  # 'trunk set' prints nothing, no output formatter

    def test_second_run_is_idempotent(self) -> None:
        fake = self.make_fake()
        args = [*self.ARGS, "--vlans", "200", "--net-names", "n200"]
        run_add(args, fake)
        before = len(fake.mutating_calls())
        reports, failed = run_add(args, fake)
        self.assertFalse(failed)
        self.assertEqual(len(fake.mutating_calls()), before)
        self.assertEqual(section(reports, "SUB-PORTS")[0].status, "WARN")

    def test_attach_failure_rolls_back_only_this_vlans_resources(self) -> None:
        fake = self.make_fake(fail_on="segmentation-id=200")
        ports_before = set(fake.ports)
        reports, failed = run_add([*self.ARGS, "--vlans", "200", "--net-names", "n200"], fake)
        self.assertTrue(failed)
        self.assertEqual(set(fake.ports), ports_before)
        self.assertEqual(fake.created_nets, [n for n in fake.created_nets if n not in fake.nets])
        self.assertIn("trunk-uuid", fake.trunks)  # existing trunk is never deleted
        self.assertNotIn("trunk-uuid", fake.deleted)
        self.assertEqual([r.name.split(":")[0] for r in section(reports, "ROLLBACK")], ["port", "network"])

    def test_dry_run_changes_nothing_and_shows_commands(self) -> None:
        fake = self.make_fake()
        reports, failed = run_add([*self.ARGS, "--vlans", "100,200", "--net-names", "x,n200", "--dry-run"], fake)
        self.assertFalse(failed)
        self.assertFalse(fake.mutating_calls())
        row = section(reports, "SUB-PORTS")[1]
        self.assertEqual(row.status, "INFO")
        self.assertIn("openstack network trunk set --subport", row.output)
        self.assertIn("openstack port create", row.output)
        self.assertNotIn("CREATED RESOURCES", dict(reports))

    def test_unknown_trunk_fails(self) -> None:
        reports, failed = run_add(["--trunk-port", "nope", "--vlans", "200", "--net-names", "n"], self.make_fake())
        self.assertTrue(failed)
        self.assertEqual(section(reports, "TRUNK")[0].status, "FAIL")

    def test_unreadable_subport_list_fails_before_changes(self) -> None:
        fake = self.make_fake(fail_on="network subport list")
        reports, failed = run_add([*self.ARGS, "--vlans", "200", "--net-names", "n"], fake)
        self.assertTrue(failed)
        self.assertFalse(fake.mutating_calls())

    def test_ambiguous_network_fails_that_vlan(self) -> None:
        fake = self.make_fake(existing_vlans={200: [("u1", "a"), ("u2", "b")]})
        reports, failed = run_add([*self.ARGS, "--vlans", "200", "--net-names", "n"], fake)
        self.assertTrue(failed)
        self.assertEqual(section(reports, "VLAN PROVIDER NETWORKS")[0].status, "FAIL")

    def test_list_trunk_vlans_parses_and_filters_non_vlan(self) -> None:
        fake = self.make_fake()
        fake.trunks["trunk-uuid"]["sub_ports"].append(
            {"port_id": "p-x", "segmentation_id": 55, "segmentation_type": "inherit"})
        with patch.object(TPC, "run_command", fake):
            bound, error = TPC.list_trunk_vlans("trunk-uuid")
        self.assertIsNone(error)
        self.assertEqual(bound, {"100": "p-s1"})

    def test_main_add_mode_exit_codes(self) -> None:
        for extra, expected in (([], 0), (["--dry-run"], 0)):
            fake = self.make_fake()
            with patch.object(TPC, "run_command", fake), patch.object(
                TPC, "preflight", return_value=[]
            ), contextlib.redirect_stdout(io.StringIO()) as out:
                code = TPC.main([*self.ARGS, "--vlans", "200", "--net-names", "n200", *extra])
            self.assertEqual(code, expected)
            self.assertIn("ADD VLANS", out.getvalue())
        fake = self.make_fake(fail_on="segmentation-id=200")
        with patch.object(TPC, "run_command", fake), patch.object(
            TPC, "preflight", return_value=[]
        ), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(TPC.main([*self.ARGS, "--vlans", "200", "--net-names", "n200"]), 1)


class ProviderPhysicalTests(unittest.TestCase):
    def test_label_filters_lookup_and_is_used_for_create(self) -> None:
        fake = FakeOpenStack()
        run(["--vlans", "100", "--net-names", "n1", "--parent-network", "parent-net",
             "--provider-physical", "vmnet2"], fake)
        lookup = next(c for c in fake.calls if c[1:3] == ["network", "list"] and "--provider-segment" in c)
        self.assertEqual(lookup[lookup.index("--provider-physical-network") + 1], "vmnet2")
        create = fake.net_creates()[0]
        self.assertEqual(create[create.index("--provider-physical-network") + 1], "vmnet2")

    def test_without_label_lookup_is_unfiltered_and_create_uses_parent(self) -> None:
        fake = FakeOpenStack()
        run(["--vlans", "100", "--net-names", "n1", "--parent-network", "parent-net"], fake)
        lookup = next(c for c in fake.calls if c[1:3] == ["network", "list"] and "--provider-segment" in c)
        self.assertNotIn("--provider-physical-network", lookup)
        create = fake.net_creates()[0]
        self.assertEqual(create[create.index("--provider-physical-network") + 1], "physnet1")

    def test_label_applies_in_add_mode(self) -> None:
        fake = AddVlansTests().make_fake()
        run_add(["--trunk-port", "trunk-port-1", "--vlans", "200", "--net-names", "n",
                 "--provider-physical", "vmnet2"], fake)
        create = fake.net_creates()[0]
        self.assertEqual(create[create.index("--provider-physical-network") + 1], "vmnet2")


def parse_quiet(args):
    parser = TPC.build_parser()
    arguments = parser.parse_args(args)
    with contextlib.redirect_stderr(io.StringIO()):
        TPC.validate_arguments(parser, arguments)
    return arguments


class ArgumentValidationTests(unittest.TestCase):
    def test_trunk_port_alone_rejects_other_options(self) -> None:
        for extra in (["--parent-network", "p"], ["--provider-physical", "x"],
                      ["--dry-run"], ["--no-rollback"]):
            with self.assertRaises(SystemExit, msg=str(extra)):
                parse_quiet(["--trunk-port", "t", *extra])

    def test_trunk_port_with_vlans_needs_net_names_and_matching_counts(self) -> None:
        for bad in (["--vlans", "100"], ["--net-names", "a"],
                    ["--vlans", "100,200", "--net-names", "a"]):
            with self.assertRaises(SystemExit, msg=str(bad)):
                parse_quiet(["--trunk-port", "t", *bad])

    def test_add_mode_rejects_parent_network(self) -> None:
        with self.assertRaises(SystemExit):
            parse_quiet(["--trunk-port", "t", "--vlans", "100", "--net-names", "a",
                         "--parent-network", "p"])

    def test_add_mode_accepts_optional_flags(self) -> None:
        parse_quiet(["--trunk-port", "t", "--vlans", "100", "--net-names", "a",
                     "--provider-physical", "x", "--dry-run", "--no-rollback"])

    def test_create_mode_still_requires_core_options(self) -> None:
        with self.assertRaises(SystemExit):
            parse_quiet(["--vlans", "100", "--net-names", "a"])
        with self.assertRaises(SystemExit):
            parse_quiet([])
        parse_quiet(["--vlans", "100", "--net-names", "a", "--parent-network", "p", "--no-rollback"])

    def test_list_trunk_conflicts(self) -> None:
        for extra in (["--vlans", "100"], ["--parent-network", "p"], ["--provider-physical", "x"],
                      ["--dry-run"], ["--no-rollback"], ["--trunk-port", "t"]):
            with self.assertRaises(SystemExit, msg=str(extra)):
                parse_quiet(["--list-trunk", *extra])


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
        self.assertFalse(fake.mutating_calls())  # strictly read-only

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
        self.assertEqual(len(fake.calls), 1)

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


class DryRunTests(unittest.TestCase):
    ARGS = ["--vlans", "100,200", "--net-names", "n1,n2",
            "--parent-network", "parent-net", "--dry-run"]

    def test_dry_run_executes_no_mutating_command(self) -> None:
        fake = FakeOpenStack(existing_vlans={100: [("uuid-x", "legacy")]})
        _, failed = run(self.ARGS, fake)
        self.assertFalse(failed)
        self.assertFalse(fake.mutating_calls())
        self.assertFalse(fake.ports or fake.trunks or fake.created_nets)

    def test_dry_run_reports_planned_commands_as_info(self) -> None:
        reports, _ = run(self.ARGS, FakeOpenStack(existing_vlans={100: [("uuid-x", "legacy")]}))
        self.assertEqual(section(reports, "PARENT PORT")[0].status, "INFO")
        self.assertIn("openstack port create", section(reports, "PARENT PORT")[0].output)
        trunks = section(reports, "TRUNKS")
        self.assertEqual(len(trunks), 1)
        self.assertIn("openstack network trunk create", trunks[0].output)
        self.assertEqual([r.status for r in section(reports, "VLAN PROVIDER NETWORKS")], ["WARN", "INFO"])
        ports = section(reports, "SUB-PORTS")
        self.assertIn("<PARENT_PORT_MAC>", ports[0].output)
        self.assertIn("openstack network trunk set --subport", ports[0].output)
        self.assertIn("segmentation-id=100", ports[0].output)
        self.assertIn("segmentation-id=200", ports[1].output)
        self.assertNotIn("CREATED RESOURCES", dict(reports))
        self.assertNotIn("ROLLBACK", dict(reports))

    def test_dry_run_missing_parent_still_fails(self) -> None:
        reports, failed = run(self.ARGS, FakeOpenStack(networks={}))
        self.assertTrue(failed)
        self.assertIn("no provider network found", section(reports, "PARENT NETWORK")[0].output)

    def test_dry_run_flag_does_not_leak_into_next_run(self) -> None:
        run(self.ARGS, FakeOpenStack())
        fake = FakeOpenStack()
        run(["--vlans", "100", "--net-names", "n1", "--parent-network", "parent-net"], fake)
        self.assertTrue(fake.calls_matching("trunk", "create"))
        self.assertTrue(TPC.LEDGER)  # real run records its resources
        run(self.ARGS, FakeOpenStack())
        self.assertFalse(TPC.LEDGER)  # ... and a following dry run starts clean

    def test_rollback_flag_does_not_leak_into_next_run(self) -> None:
        run(["--vlans", "100", "--net-names", "n1", "--parent-network", "parent-net", "--no-rollback"],
            FakeOpenStack(fail_on="trunk set"))
        fake = FakeOpenStack(fail_on="trunk set")
        run(["--vlans", "100", "--net-names", "n1", "--parent-network", "parent-net"], fake)
        self.assertTrue(fake.deleted)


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

    def test_is_timeout(self) -> None:
        self.assertTrue(TPC.is_timeout("timed out after 120s: openstack port create"))
        self.assertFalse(TPC.is_timeout("rc=1: boom"))
        self.assertFalse(TPC.is_timeout(None))


class AddVlansGapTests(unittest.TestCase):
    """Edge and failure paths of add mode (created sub-ports)."""

    ARGS = ["--trunk-port", "trunk-port-1"]

    def make_fake(self, **kwargs) -> FakeOpenStack:
        return AddVlansTests().make_fake(**kwargs)

    def test_trunk_by_uuid(self) -> None:
        fake = self.make_fake()
        reports, failed = run_add(["--trunk-port", "trunk-uuid", "--vlans", "200", "--net-names", "n200"], fake)
        self.assertFalse(failed)
        self.assertEqual(len(fake.trunks["trunk-uuid"]["sub_ports"]), 2)

    def test_partial_success_keeps_good_vlan_and_reports_failure(self) -> None:
        fake = self.make_fake(fail_on="segmentation-id=200")
        reports, failed = run_add([*self.ARGS, "--vlans", "200,300", "--net-names", "n200,n300"], fake)
        self.assertTrue(failed)
        ids = sorted(s["segmentation_id"] for s in fake.trunks["trunk-uuid"]["sub_ports"])
        self.assertEqual(ids, [100, 300])
        self.assertEqual([r.status for r in section(reports, "SUB-PORTS")], ["FAIL", "OK"])
        self.assertTrue(any(n["name"] == "n300" for n in fake.nets.values()))
        self.assertFalse(any(n["name"] == "n200" for n in fake.nets.values()))  # rolled back

    def test_port_create_failure_rolls_back_new_network(self) -> None:
        fake = self.make_fake(fail_on="port create")
        reports, failed = run_add([*self.ARGS, "--vlans", "200", "--net-names", "n200"], fake)
        self.assertTrue(failed)
        self.assertFalse(any(n["name"] == "n200" for n in fake.nets.values()))
        self.assertEqual([r.name.split(":")[0] for r in section(reports, "ROLLBACK")], ["network"])
        self.assertEqual(len(fake.trunks["trunk-uuid"]["sub_ports"]), 1)

    def test_port_create_failure_keeps_existing_network(self) -> None:
        fake = self.make_fake(fail_on="port create", existing_vlans={200: [("uuid-200", "net-200")]})
        run_add([*self.ARGS, "--vlans", "200", "--net-names", "n200"], fake)
        self.assertIn("uuid-200", fake.nets)

    def test_unreadable_parent_port_fails_before_changes(self) -> None:
        fake = self.make_fake()
        del fake.ports["p-parent"]
        reports, failed = run_add([*self.ARGS, "--vlans", "200", "--net-names", "n"], fake)
        self.assertTrue(failed)
        self.assertIn("cannot read parent port", section(reports, "TRUNK")[0].output)
        self.assertFalse(fake.mutating_calls())

    def test_unresolvable_parent_network_fails_unless_physnet_given(self) -> None:
        fake = self.make_fake()
        fake.ports["p-parent"]["network_id"] = "gone"
        reports, failed = run_add([*self.ARGS, "--vlans", "200", "--net-names", "n"], fake)
        self.assertTrue(failed)
        self.assertIn("cannot resolve the parent port's network", section(reports, "TRUNK")[0].output)
        self.assertFalse(fake.mutating_calls())
        fake = self.make_fake()
        fake.ports["p-parent"]["network_id"] = "gone"
        _, failed = run_add([*self.ARGS, "--vlans", "200", "--net-names", "n",
                             "--provider-physical", "vmnet2"], fake)
        self.assertFalse(failed)

    def test_new_network_name_already_taken_fails_that_vlan(self) -> None:
        fake = FakeOpenStack(networks={"parent-net": "uuid-parent-net", "taken": "uuid-taken"})
        template = self.make_fake()
        fake.ports, fake.trunks = template.ports, template.trunks
        reports, failed = run_add([*self.ARGS, "--vlans", "200", "--net-names", "taken"], fake)
        self.assertTrue(failed)
        self.assertIn("already exists", section(reports, "VLAN PROVIDER NETWORKS")[0].output)
        self.assertFalse(fake.mutating_calls())

    def test_timeout_on_subport_add_is_reconciled(self) -> None:
        fake = self.make_fake(timeout_on="trunk set")
        reports, failed = run_add([*self.ARGS, "--vlans", "200", "--net-names", "n200"], fake)
        self.assertFalse(failed)
        self.assertEqual(section(reports, "SUB-PORTS")[0].status, "OK")
        self.assertEqual(len(fake.trunks["trunk-uuid"]["sub_ports"]), 2)

    def test_non_active_trunk_warns_but_proceeds(self) -> None:
        fake = self.make_fake()
        fake.trunks["trunk-uuid"]["status"] = "ERROR"
        reports, failed = run_add([*self.ARGS, "--vlans", "200", "--net-names", "n200"], fake)
        self.assertFalse(failed)
        self.assertEqual(section(reports, "TRUNK")[0].status, "WARN")
        self.assertIn("Status: ERROR", section(reports, "TRUNK")[0].output)

    def test_bound_vlan_is_not_looked_up(self) -> None:
        fake = self.make_fake()
        run_add([*self.ARGS, "--vlans", "100,200", "--net-names", "x,n200"], fake)
        looked_up = [c for c in fake.calls if "--provider-segment" in c and "list" in c]
        self.assertEqual([c[c.index("--provider-segment") + 1] for c in looked_up], ["200"])

    def test_existing_network_on_other_physnet_is_not_reused(self) -> None:
        fake = self.make_fake(existing_vlans={200: [("uuid-200", "net-200")]})
        fake.nets["uuid-200"]["physnet"] = "other"
        reports, failed = run_add([*self.ARGS, "--vlans", "200", "--net-names", "n200"], fake)
        self.assertFalse(failed)
        (create,) = fake.net_creates()
        self.assertEqual(create[create.index("--provider-physical-network") + 1], "physnet1")
        port = fake.calls_matching("port", "create")[0]
        self.assertNotEqual(port[port.index("--network") + 1], "uuid-200")

    def test_explicit_physnet_can_reuse_network_on_that_physnet(self) -> None:
        fake = self.make_fake(existing_vlans={200: [("uuid-200", "net-200")]})
        fake.nets["uuid-200"]["physnet"] = "other"
        _, failed = run_add([*self.ARGS, "--vlans", "200", "--net-names", "n200",
                             "--provider-physical", "other"], fake)
        self.assertFalse(failed)
        self.assertEqual(fake.net_creates(), [])


class UserSubportTests(unittest.TestCase):
    """--subports: attach ports the user created; the network comes from the VLAN ID."""

    ARGS = ["--trunk-port", "trunk-port-1"]

    def make_fake(self, extra_vlans=None, **kwargs) -> FakeOpenStack:
        vlans = {200: [("uuid-net-200", "net-200")], 300: [("uuid-net-300", "net-300")]}
        vlans.update(extra_vlans or {})
        fake = AddVlansTests().make_fake(existing_vlans=vlans, **kwargs)
        fake.ports["p-user1"] = {"id": "p-user1", "name": "my-port-200", "network_id": "uuid-net-200",
                                 "mac_address": "fa:16:3e:11:22:33"}
        fake.ports["p-user2"] = {"id": "p-user2", "name": "my-port-300", "network_id": "uuid-net-300",
                                 "mac_address": "fa:16:3e:11:22:44"}
        return fake

    def add(self, fake, vlans="200", ports="my-port-200", extra=()):
        return run_add([*self.ARGS, "--vlans", vlans, "--subports", ports, *extra], fake)

    def test_attaches_by_name_and_creates_nothing(self) -> None:
        fake = self.make_fake()
        reports, failed = self.add(fake)
        self.assertFalse(failed)
        self.assertEqual(section(reports, "SUB-PORTS")[0].status, "OK")
        self.assertIn("net-200", section(reports, "VLAN PROVIDER NETWORKS")[0].output)
        self.assertEqual(fake.net_creates(), [])
        self.assertEqual(fake.calls_matching("port", "create"), [])
        (add,) = fake.calls_matching("trunk", "set")
        self.assertEqual(add[-1], "trunk-uuid")
        self.assertEqual(subport_spec(add),  # port resolved to its UUID
                         {"port": "p-user1", "segmentation-type": "vlan", "segmentation-id": "200"})

    def test_attaches_by_uuid(self) -> None:
        fake = self.make_fake()
        _, failed = self.add(fake, ports="p-user1")
        self.assertFalse(failed)
        self.assertEqual(len(fake.trunks["trunk-uuid"]["sub_ports"]), 2)

    def test_several_vlans_positionally_matched(self) -> None:
        fake = self.make_fake()
        _, failed = self.add(fake, "200,300", "my-port-200,p-user2")
        self.assertFalse(failed)
        bound = {s["segmentation_id"]: s["port_id"] for s in fake.trunks["trunk-uuid"]["sub_ports"]}
        self.assertEqual(bound, {100: "p-s1", 200: "p-user1", 300: "p-user2"})

    def test_port_in_other_vlans_network_is_rejected(self) -> None:
        fake = self.make_fake()
        reports, failed = self.add(fake, "200", "my-port-300")
        self.assertTrue(failed)
        self.assertEqual(section(reports, "VLAN PROVIDER NETWORKS")[0].status, "FAIL")
        self.assertFalse(fake.mutating_calls())

    def test_vlan_without_network_or_unknown_port_is_rejected(self) -> None:
        for kwargs in ({"vlans": "400"}, {"ports": "nope"}):
            fake = self.make_fake()
            _, failed = self.add(fake, **kwargs)
            self.assertTrue(failed, msg=str(kwargs))
            self.assertFalse(fake.mutating_calls())

    def test_duplicate_vlan_networks_resolved_by_the_port(self) -> None:
        fake = self.make_fake()
        fake.nets["uuid-dup"] = {"name": "dup-200", "vlan": 200, "physnet": "other"}
        _, failed = self.add(fake)  # port is in net-200, one of the two matches
        self.assertFalse(failed)

    def test_provider_physical_narrows_the_network_lookup(self) -> None:
        fake = self.make_fake()
        fake.nets["uuid-net-200"]["physnet"] = "other"
        _, failed = self.add(fake, extra=["--provider-physical", "physnet1"])
        self.assertTrue(failed)  # net-200 is on 'other', so no VLAN 200 network matches
        self.assertFalse(fake.mutating_calls())
        _, failed = self.add(fake, extra=["--provider-physical", "other"])
        self.assertFalse(failed)

    def test_parent_port_cannot_be_a_subport(self) -> None:
        fake = self.make_fake()
        fake.ports["p-parent"]["network_id"] = "uuid-net-200"
        reports, failed = self.add(fake, ports="p-parent")
        self.assertTrue(failed)
        self.assertIn("parent port", section(reports, "SUB-PORTS")[0].output)
        self.assertFalse(fake.mutating_calls())

    def test_vlan_bound_to_other_port_fails_same_port_is_idempotent(self) -> None:
        fake = self.make_fake(extra_vlans={100: [("uuid-net-100", "net-100")]})
        fake.ports["p-user3"] = {"id": "p-user3", "name": "p3", "network_id": "uuid-net-100"}
        reports, failed = self.add(fake, "100", "p3")
        self.assertTrue(failed)
        self.assertIn("already on trunk", section(reports, "SUB-PORTS")[0].output)
        fake.ports["p-s1"] = {"id": "p-s1", "name": "s1", "network_id": "uuid-net-100"}
        reports, failed = self.add(fake, "100", "s1")
        self.assertFalse(failed)
        self.assertEqual(section(reports, "SUB-PORTS")[0].status, "WARN")
        self.assertFalse(fake.mutating_calls())

    def test_port_already_on_this_trunk_under_other_vlan_fails(self) -> None:
        fake = self.make_fake()
        fake.ports["p-s1"] = {"id": "p-s1", "name": "s1", "network_id": "uuid-net-200"}
        reports, failed = self.add(fake, "200", "s1")
        self.assertTrue(failed)
        self.assertIn("as VLAN 100", section(reports, "SUB-PORTS")[0].output)

    def test_port_owned_by_another_trunk_is_rejected(self) -> None:
        for key, value in (("device_owner", "trunk:subport"), ("trunk_details", {"trunk_id": "x"})):
            fake = self.make_fake()
            fake.ports["p-user1"][key] = value
            _, failed = self.add(fake)
            self.assertTrue(failed, msg=key)
            self.assertFalse(fake.mutating_calls())

    def test_attach_failure_leaves_port_untouched_and_deletes_nothing(self) -> None:
        fake = self.make_fake(fail_on="segmentation-id=200")
        reports, failed = self.add(fake)
        self.assertTrue(failed)
        self.assertIn("p-user1", fake.ports)
        self.assertEqual(fake.deleted, [])
        self.assertNotIn("ROLLBACK", dict(reports))

    def test_one_bad_port_does_not_stop_the_others(self) -> None:
        fake = self.make_fake()
        reports, failed = self.add(fake, "200,300", "nope,p-user2")
        self.assertTrue(failed)
        self.assertEqual([r.status for r in section(reports, "SUB-PORTS")], ["FAIL", "OK"])

    def test_dry_run_plans_only_subport_add(self) -> None:
        fake = self.make_fake()
        reports, failed = self.add(fake, extra=["--dry-run"])
        self.assertFalse(failed)
        self.assertFalse(fake.mutating_calls())
        row = section(reports, "SUB-PORTS")[0]
        self.assertEqual(row.status, "INFO")
        self.assertIn("openstack network trunk set --subport", row.output)
        self.assertNotIn("port create", row.output)

    def test_second_run_is_idempotent(self) -> None:
        fake = self.make_fake()
        self.add(fake)
        before = len(fake.mutating_calls())
        reports, failed = self.add(fake)
        self.assertFalse(failed)
        self.assertEqual(len(fake.mutating_calls()), before)
        self.assertEqual(section(reports, "SUB-PORTS")[0].status, "WARN")

    def test_main_exit_codes(self) -> None:
        base = [*self.ARGS, "--vlans", "200", "--subports", "my-port-200"]
        for extra, expected in (([], 0), (["--dry-run"], 0)):
            fake = self.make_fake()
            with patch.object(TPC, "run_command", fake), patch.object(
                TPC, "preflight", return_value=[]
            ), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(TPC.main([*base, *extra]), expected)
            self.assertIn("ADD VLANS", out.getvalue())
        fake = self.make_fake(fail_on="segmentation-id=200")
        with patch.object(TPC, "run_command", fake), patch.object(
            TPC, "preflight", return_value=[]
        ), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(TPC.main(base), 1)


class SubportArgumentTests(unittest.TestCase):
    BASE = ["--trunk-port", "t", "--vlans", "100,200"]

    def test_valid_without_net_names(self) -> None:
        arguments = parse_quiet([*self.BASE, "--subports", "p1,p2"])
        self.assertEqual(arguments.subports, ["p1", "p2"])
        self.assertIsNone(arguments.net_names)

    def test_rejected_combinations(self) -> None:
        bad = (
            [*self.BASE, "--net-names", "a,b", "--subports", "p1,p2"],  # --net-names not allowed
            [*self.BASE, "--subports", "p1"],  # count mismatch
            [*self.BASE, "--subports", "p1,p1"],  # duplicate port
            ["--trunk-port", "t", "--subports", "p1"],  # no --vlans
            ["--vlans", "100", "--net-names", "a", "--parent-network", "p", "--subports", "p1"],  # create mode
            ["--vlans", "100", "--parent-network", "p", "--subports", "p1"],
            ["--list-trunk", "--subports", "p1"],
            [*self.BASE, "--parent-network", "p", "--subports", "p1,p2"],
        )
        for args in bad:
            with self.assertRaises(SystemExit, msg=str(args)):
                parse_quiet(args)

    def test_net_names_still_required_without_subports(self) -> None:
        with self.assertRaises(SystemExit):
            parse_quiet(self.BASE)


if __name__ == "__main__":
    unittest.main()
