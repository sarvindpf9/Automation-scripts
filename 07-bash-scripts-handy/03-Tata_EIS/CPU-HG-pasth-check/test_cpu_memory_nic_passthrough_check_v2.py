from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT_PATH = Path(__file__).with_name("cpu_memory_nic_passthrough_check_v2.py")


def load_script() -> types.ModuleType:
    rich_module = types.ModuleType("rich")
    rich_module.box = object()
    console_module = types.ModuleType("rich.console")
    console_module.Console = object
    table_module = types.ModuleType("rich.table")
    table_module.Table = object
    text_module = types.ModuleType("rich.text")
    text_module.Text = object
    with patch.dict(
        sys.modules,
        {
            "rich": rich_module,
            "rich.console": console_module,
            "rich.table": table_module,
            "rich.text": text_module,
        },
    ):
        spec = importlib.util.spec_from_file_location("pinning_check", SCRIPT_PATH)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"unable to load {SCRIPT_PATH}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


CHECK = load_script()


class CpuListTests(unittest.TestCase):
    def test_round_trip_cpu_list(self) -> None:
        expanded = CHECK.parse_cpu_list("0-3,8,10-11")
        self.assertEqual(expanded, {0, 1, 2, 3, 8, 10, 11})
        self.assertEqual(CHECK.compress_cpu_list(expanded), "0-3,8,10-11")

    def test_validates_pci_bdf(self) -> None:
        self.assertEqual(CHECK.parse_pci_bdf("0000:AF:00.1"), "0000:af:00.1")
        with self.assertRaises(CHECK.argparse.ArgumentTypeError):
            CHECK.parse_pci_bdf("af:00.1")

    def test_parses_explicit_node_hugepages(self) -> None:
        self.assertEqual(CHECK.parse_node_page_count("1:32"), (1, 32))
        with self.assertRaises(CHECK.argparse.ArgumentTypeError):
            CHECK.parse_node_page_count("32")

class PlanTests(unittest.TestCase):
    def test_collects_configured_hugepages_for_each_node(self) -> None:
        values = {
            "node0": "32\n",
            "node1": "16\n",
        }

        def read_node(path: Path) -> str:
            return values[path.parts[-4]]

        with patch.object(CHECK, "read_text", side_effect=read_node):
            hugepages = CHECK.collect_node_hugepages_1g([0, 1])

        self.assertEqual(hugepages, {0: 32, 1: 16})

    def test_rejects_unreadable_hugepage_count(self) -> None:
        with patch.object(CHECK, "read_text", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "count is unreadable"):
                CHECK.collect_node_hugepages_1g([0])

    def test_rejects_invalid_hugepage_count(self) -> None:
        with patch.object(CHECK, "read_text", return_value="invalid\n"):
            with self.assertRaisesRegex(RuntimeError, "invalid 1 GiB hugepage count"):
                CHECK.collect_node_hugepages_1g([0])

    def test_keeps_smt_siblings_together_and_calculates_memory(self) -> None:
        records = [
            CHECK.CpuRecord(0, 0, 0, 0), CHECK.CpuRecord(4, 0, 0, 0),
            CHECK.CpuRecord(1, 0, 0, 1), CHECK.CpuRecord(5, 0, 0, 1),
            CHECK.CpuRecord(2, 0, 0, 2), CHECK.CpuRecord(6, 0, 0, 2),
            CHECK.CpuRecord(3, 0, 0, 3), CHECK.CpuRecord(7, 0, 0, 3),
        ]
        plans = CHECK.calculate_plan(
            records, {0: 65536}, 1, 1, 16384, 2, {0: 32}
        )
        self.assertEqual(plans[0].host_cpus, (0, 4))
        self.assertEqual(plans[0].shared_cpus, (1, 5))
        self.assertEqual(plans[0].dedicated_cpus, (2, 6, 3, 7))
        self.assertEqual(plans[0].hugepages_1g, 32)

    def test_requires_explicit_hugepage_capacity(self) -> None:
        records = [CHECK.CpuRecord(c, 0, 0, c) for c in range(4)]
        plans = CHECK.calculate_plan(records, {0: 32768}, 1, 0, 8192, 0)
        self.assertEqual(plans[0].hugepages_1g, 0)
        with self.assertRaisesRegex(ValueError, "each detected NUMA node"):
            CHECK.calculate_plan(records, {0: 32768}, 1, 0, 8192, 0, {1: 8})
        with self.assertRaisesRegex(ValueError, "only 24 fit"):
            CHECK.calculate_plan(records, {0: 32768}, 1, 0, 8192, 0, {0: 25})

    def test_distributes_host_wide_policy_across_numa_nodes(self) -> None:
        records = []
        for node in (0, 1):
            for core in range(20):
                records.extend(
                    [
                        CHECK.CpuRecord(node * 100 + core, node, node, core),
                        CHECK.CpuRecord(node * 100 + 40 + core, node, node, core),
                    ]
                )
        plans = CHECK.calculate_plan(
            records,
            {0: 65536, 1: 65536},
            16,
            0,
            16384,
            0,
        )
        self.assertEqual([len(plan.host_cpus) for plan in plans], [16, 16])
        self.assertEqual([plan.host_memory_mib for plan in plans], [8192, 8192])
        self.assertEqual(sum(plan.host_memory_mib for plan in plans), 16384)

    def test_rejects_reservations_that_consume_all_cores(self) -> None:
        records = [CHECK.CpuRecord(0, 0, 0, 0), CHECK.CpuRecord(1, 0, 0, 1)]
        with self.assertRaisesRegex(ValueError, "capacity"):
            CHECK.calculate_plan(records, {0: 32768}, 1, 1, 16384, 0)

    def test_single_vm_plan_keeps_only_target_node_as_pinned_capacity(self) -> None:
        records = []
        for node in (0, 1):
            for core in range(4):
                records.extend(
                    [
                        CHECK.CpuRecord(node * 8 + core, node, node, core),
                        CHECK.CpuRecord(node * 8 + 4 + core, node, node, core),
                    ]
                )
        plans = CHECK.calculate_single_vm_numa_plan(
            records,
            {0: 32768, 1: 32768},
            1,
            1,
            8192,
            0,
            {0: 0, 1: 16},
        )

        self.assertEqual(plans[0].host_cpus, (0, 4, 1, 5, 2, 6, 3, 7))
        self.assertEqual(plans[0].dedicated_cpus, ())
        self.assertEqual(plans[0].host_memory_mib, 8192)
        self.assertEqual(plans[1].host_cpus, ())
        self.assertEqual(plans[1].shared_cpus, (8, 12))
        self.assertEqual(plans[1].dedicated_cpus, (9, 13, 10, 14, 11, 15))
        self.assertEqual(plans[1].host_memory_mib, 0)

    def test_single_vm_plan_rejects_hugepages_on_non_target_node(self) -> None:
        records = [
            CHECK.CpuRecord(cpu, node, node, cpu % 2)
            for node in (0, 1)
            for cpu in range(node * 2, node * 2 + 2)
        ]
        with self.assertRaisesRegex(ValueError, "zero 1 GB hugepages"):
            CHECK.calculate_single_vm_numa_plan(
                records,
                {0: 8192, 1: 8192},
                1,
                1,
                4096,
                0,
                {0: 1, 1: 4},
            )

    def test_single_vm_request_validates_requested_capacity(self) -> None:
        plans = [
            CHECK.NodePlan(
                node=1,
                total_physical_cores=18,
                host_physical_cores=0,
                shared_physical_cores=2,
                dedicated_physical_cores=16,
                total_memory_mib=48365,
                host_memory_mib=0,
                host_cpus=(),
                shared_cpus=(18, 19, 54, 55),
                dedicated_cpus=tuple(range(32)),
                hugepages_1g=32,
                reserved_hugepages_1g=0,
            )
        ]
        self.assertEqual(
            CHECK.validate_single_vm_request(plans, 1, 32, 32768, True),
            (32, 32768),
        )
        with self.assertRaisesRegex(ValueError, "between 1 and 32"):
            CHECK.validate_single_vm_request(plans, 1, 34, 32768, True)
        with self.assertRaisesRegex(ValueError, "whole number of GiB"):
            CHECK.validate_single_vm_request(plans, 1, 32, 32000, True)


class SizingTests(unittest.TestCase):
    RECORDS = [CHECK.CpuRecord(c, 0, 0, c % 20) for c in range(20)]

    def test_uses_requested_policy_and_honours_overrides(self) -> None:
        sizing = CHECK.derive_sizing(self.RECORDS, {0: 65536}, None, None, None, None)
        self.assertEqual((sizing.host_cores, sizing.shared_cores), (8, 0))
        self.assertEqual(sizing.host_memory_mib, 16384)
        self.assertEqual(sizing.sources[0], "script default")
        forced = CHECK.derive_sizing(self.RECORDS, {0: 65536}, 3, None, None, None)
        self.assertEqual(forced.host_cores, 3)
        self.assertEqual(forced.sources[0], "CLI override")

    def test_detect_os_family(self) -> None:
        self.assertEqual(CHECK.detect_os_family('ID=ubuntu\nID_LIKE=debian'), "debian")
        self.assertEqual(CHECK.detect_os_family('ID="rocky"\nID_LIKE="rhel centos fedora"'), "rhel")

    def test_detected_os_name_is_short(self) -> None:
        self.assertEqual(
            CHECK.detected_os_name('NAME="Ubuntu"\nVERSION_ID="24.04"\nPRETTY_NAME="Ubuntu 24.04.2 LTS"'),
            "Ubuntu 24.04.2 LTS",
        )
        self.assertEqual(
            CHECK.detected_os_name('NAME="Rocky Linux"\nVERSION_ID="10.2"'),
            "Rocky Linux 10.2",
        )

    def test_guide_contains_calculated_values(self) -> None:
        records = [CHECK.CpuRecord(c, 0, 0, c) for c in range(8)]
        plans = CHECK.calculate_plan(
            records, {0: 65536}, 1, 0, 8192, 0, {0: 32}
        )
        text = "\n".join(
            row.output
            for row in CHECK.guide_rows(
                plans,
                None,
                "debian",
                "intel_iommu=on",
                ("8086", "1572"),
                None,
                False,
                "no --pci-bdf supplied",
            )
        )
        self.assertIn("irqaffinity=0", text)
        self.assertIn("hugepages=0:32", text)
        self.assertIn("update-grub", text)
        self.assertIn("BLOCKED: no --pci-bdf supplied", text)

    def _guide_text(self, os_family: str, gpu, bdf=None, safe=False) -> str:
        records = [CHECK.CpuRecord(c, 0, 0, c) for c in range(8)]
        plans = CHECK.calculate_plan(
            records, {0: 65536}, 1, 0, 8192, 0, {0: 32}
        )
        return "\n".join(
            row.output
            for row in CHECK.guide_rows(
                plans, bdf, os_family, "intel_iommu=on", ("8086", "1572"),
                "type-PCI", safe, "ok" if safe else "blocked", gpu,
            )
        )

    def test_parse_gpu_prestate(self) -> None:
        state = CHECK.parse_gpu_prestate(
            '#!/bin/bash\nSLOTS="0000:17:00.0 0000:18:00.0"\n', True, True,
            'GRUB_CMDLINE_LINUX_DEFAULT="intel_iommu=on kvm.ignore_msrs=1"',
        )
        self.assertTrue(state.detected)
        self.assertTrue(state.iommu_in_grub)
        self.assertEqual(state.slots, ("0000:17:00.0", "0000:18:00.0"))
        self.assertFalse(CHECK.parse_gpu_prestate(None, False, False, None).detected)

    def test_guide_after_gpu_script_appends_and_skips_gpu_slots(self) -> None:
        gpu = CHECK.GpuPrestate(True, ("0000:17:00.0",), True)
        debian = self._guide_text("debian", gpu)
        self.assertIn("GPU slots owned by pf9-vfio-bind.service: 0000:17:00.0", debian)
        self.assertIn(">> /etc/default/grub.d/99-isolation.cfg", debian)
        self.assertIn("lspci -ks 0000:17:00.0", debian)
        self.assertNotIn("cat /sys/devices/system/cpu/isolated\n", debian)
        rhel = self._guide_text("rhel", gpu)
        self.assertIn("grubby --update-kernel=ALL", rhel)

    def test_guide_blocks_nic_bdf_claimed_by_gpu_script(self) -> None:
        gpu = CHECK.GpuPrestate(True, ("0000:17:00.0",), True)
        text = self._guide_text("debian", gpu, bdf="0000:17:00.0", safe=True)
        self.assertIn("BLOCKED: 0000:17:00.0 is already bound to vfio-pci for GPU", text)
        self.assertNotIn("driverctl set-override", text)

    def test_assess_kernel_args_states(self) -> None:
        grub = 'GRUB_CMDLINE_LINUX_DEFAULT="intel_iommu=on iommu=pt"\nGRUB_CMDLINE_LINUX="$GRUB_CMDLINE_LINUX hugepages=32"'
        live = "BOOT_IMAGE=x ro intel_iommu=on"
        states = {s.token: s.state for s in CHECK.assess_kernel_args(
            ["intel_iommu=on", "iommu=pt", "hugepages=56", "irqaffinity=0"], live, grub)}
        self.assertEqual(states, {"intel_iommu=on": "found", "iommu=pt": "pending",
                                  "hugepages=56": "conflict", "irqaffinity=0": "missing"})

    def test_step4_lists_found_missing_and_simple_commands(self) -> None:
        records = [CHECK.CpuRecord(c, 0, 0, c) for c in range(8)]
        plans = CHECK.calculate_plan(
            records, {0: 65536}, 1, 0, 8192, 0, {0: 32}
        )
        rows = {r.name[:2]: r for r in CHECK.guide_rows(
            plans, None, "rhel", "intel_iommu=on", ("8086", "1572"), None, False, "x",
            None, "intel_iommu=on", 'GRUB_CMDLINE_LINUX="rd.lvm=1"')}
        step4 = rows["4."]
        self.assertIn("FOUND    intel_iommu=on", step4.output)
        self.assertIn("MISSING  irqaffinity=0", step4.output)
        self.assertIn("grubby --update-kernel=ALL", step4.output)
        self.assertNotIn("WANT=", step4.output)
        self.assertEqual(step4.status, "INFO")

    def test_step4_nothing_to_add(self) -> None:
        records = [CHECK.CpuRecord(c, 0, 0, c) for c in range(8)]
        plans = CHECK.calculate_plan(
            records, {0: 65536}, 1, 0, 8192, 0, {0: 32}
        )
        live = ("intel_iommu=on iommu=pt default_hugepagesz=1G hugepagesz=1G "
                "hugepages=0:32 irqaffinity=0 transparent_hugepage=never "
                "isolcpus=domain,managed_irq,1-7 nohz_full=1-7 rcu_nocbs=1-7")
        step4 = [r for r in CHECK.guide_rows(
            plans, None, "debian", "intel_iommu=on", ("8086", "1572"), None, False, "x", None, live, "")
            if r.name.startswith("4.")][0]
        self.assertEqual(step4.status, "OK")
        self.assertIn("Nothing to add.", step4.output)

    def test_nova_stanza_has_all_section_headers(self) -> None:
        text = self._guide_text("debian", CHECK.GpuPrestate(False, (), False), bdf="0000:17:00.0", safe=True)
        for header in ("[compute]", "[DEFAULT]", "[pci]"):
            self.assertIn(header, text)
        self.assertLess(text.index("[pci]"), text.index("device_spec ="))
        import json
        alias = [l for l in text.splitlines() if l.startswith("alias = ")][0][len("alias = "):]
        self.assertEqual(json.loads(alias)["name"], "pci_8086_1572_pci")
        self.assertEqual(json.loads(alias)["numa_policy"], "required")
        spec = [l for l in text.splitlines() if l.startswith("device_spec = ")][0][len("device_spec = "):]
        self.assertEqual(json.loads(spec), {"address": "0000:17:00.0"})

    def test_step4_prescribes_consistent_cpu_isolation(self) -> None:
        text = self._guide_text("debian", CHECK.GpuPrestate(False, (), False))
        self.assertIn("isolcpus=domain,managed_irq,1-7", text)
        self.assertIn("nohz_full=1-7", text)
        self.assertIn("rcu_nocbs=1-7", text)

    def test_render_section_disables_rich_markup(self) -> None:
        rows_seen = []

        class FakeTable:
            def __init__(self, *args, **kwargs) -> None: pass
            def add_column(self, *args, **kwargs) -> None: pass
            def add_row(self, *cells) -> None: rows_seen.append(cells)

        class FakeText(str):
            def __new__(cls, value, style=None): return super().__new__(cls, value)

        class FakeConsole:
            def print(self, *args) -> None: pass

        with patch.object(CHECK, "Table", FakeTable), patch.object(CHECK, "Text", FakeText), \
                patch.object(CHECK, "box", types.SimpleNamespace(ROUNDED=None)), \
                patch.object(CHECK, "status_text", lambda status: status):
            CHECK.render_section(FakeConsole(), "t", [CHECK.result("n", "INFO", "[pci]\ndevice_spec = x")])
        self.assertIsInstance(rows_seen[0][2], FakeText)

    def _smt_records(self, threads: int):
        return [CHECK.CpuRecord(c * threads + t, 0, 0, c) for c in range(4) for t in range(threads)]

    def test_detect_smt_state(self) -> None:
        on = CHECK.detect_smt_state("1\n", "on\n", self._smt_records(2))
        self.assertEqual((on.active, on.control, on.threads_per_core, on.consistent), (True, "on", 2, True))
        off = CHECK.detect_smt_state("0\n", "off\n", self._smt_records(1))
        self.assertEqual((off.active, off.threads_per_core, off.consistent), (False, 1, True))
        mismatch = CHECK.detect_smt_state("0\n", "off\n", self._smt_records(2))
        self.assertFalse(mismatch.consistent)
        self.assertIsNone(CHECK.detect_smt_state(None, None, self._smt_records(1)).active)

    def test_with_smt_flag_parses_and_defaults_off(self) -> None:
        self.assertFalse(CHECK.build_parser().parse_args([]).with_smt)
        self.assertTrue(CHECK.build_parser().parse_args(["--with-smt"]).with_smt)

    def test_guide_follows_smt_state(self) -> None:
        records = [CHECK.CpuRecord(c, 0, 0, c) for c in range(8)]
        plans = CHECK.calculate_plan(
            records, {0: 65536}, 1, 0, 8192, 0, {0: 32}
        )

        def guide(smt):
            return "\n".join(r.output for r in CHECK.guide_rows(
                plans, None, "debian", "intel_iommu=on", ("8086", "1572"), None, False, "x",
                None, "", "", smt))

        on = guide(CHECK.detect_smt_state("1", "on", self._smt_records(2)))
        self.assertIn("--property hw:cpu_thread_policy=require", on)
        off = guide(CHECK.detect_smt_state("0", "off", self._smt_records(1)))
        self.assertNotIn("--property hw:cpu_thread_policy", off)
        self.assertIn("SMT is off", off)
        self.assertIn("add hw:cpu_thread_policy=require only when SMT", guide(None))  # default unchanged
        self.assertNotIn("--property hw:cpu_thread_policy", guide(None))

    def test_smt_rows_report_logical_cpu_counts(self) -> None:
        records = self._smt_records(2)
        plans = CHECK.calculate_plan(
            records, {0: 65536}, 1, 0, 8192, 0, {0: 32}
        )
        rows = CHECK.smt_rows(CHECK.detect_smt_state("1", "on", records), plans)
        effect = [r for r in rows if r.name == "Sizing effect"][0].output
        self.assertIn("host/shared/dedicated: 2/0/6", effect)

    def test_group_by_numa_flags_shared_nodes(self) -> None:
        groups = CHECK.group_by_numa(
            {"0000:17:00.0": "0", "0000:18:00.0": "0", "0000:af:00.0": "1", "0000:b0:00.0": "-1"}
        )
        self.assertEqual(groups, {"0": ["0000:17:00.0", "0000:18:00.0"], "1": ["0000:af:00.0"]})

    def test_kernel_rows_show_only_active_prescribed_parameters(self) -> None:
        rows = CHECK.recommended_kernel_rows(
            "BOOT_IMAGE=x intel_iommu=on iommu=pt hugepages=0:16 "
            "irqaffinity=0-3 isolcpus=4-7 nohz_full=4-7 rcu_nocbs=4-7 quiet",
            "intel_iommu=on",
        )
        names = [row.name for row in rows]
        self.assertEqual(
            names,
            ["intel_iommu", "iommu", "hugepages", "irqaffinity", "isolcpus", "nohz_full", "rcu_nocbs"],
        )

    def test_nic_inventory_omits_host_used_devices(self) -> None:
        inventory = (
            "0000:17:00.0 Ethernet controller [0200]: Example unused NIC [1234:0001]\n"
            "\tKernel driver in use: ixgbe\n"
            "0000:18:00.0 Ethernet controller [0200]: Example host NIC [1234:0002]\n"
            "\tKernel driver in use: ixgbe"
        )

        def command(args, timeout=CHECK.COMMAND_TIMEOUT):
            if args[:2] == ["lspci", "-Dnnk"]:
                return CHECK.CommandResult(tuple(args), 0, inventory, "")
            return CHECK.CommandResult(tuple(args), 127, "", "not installed")

        def safety(bdf):
            if bdf == "0000:17:00.0":
                return True, "unused"
            return False, "host address present"

        with patch.object(CHECK, "run_command", side_effect=command), patch.object(
            CHECK, "pci_binding_safety", side_effect=safety
        ), patch.object(CHECK, "read_text", return_value=None):
            rows = CHECK.collect_pci_devices(
                ["0000:17:00.0", "0000:18:00.0"]
            )

        names = [row.name for row in rows]
        self.assertIn("0000:17:00.0", names)
        self.assertNotIn("0000:18:00.0", names)

        with patch.object(CHECK, "run_command", side_effect=command), patch.object(
            CHECK, "pci_binding_safety", side_effect=safety
        ), patch.object(CHECK, "read_pci_numa_node", return_value="1"):
            rows = CHECK.collect_pci_devices([], include_blocked=True)

        blocked = next(row for row in rows if row.name == "0000:18:00.0")
        self.assertEqual(blocked.status, "WARN")
        self.assertIn("NUMA node: 1", blocked.output)
        self.assertIn("Blocked: host address present", blocked.output)

    def test_pci_bdf_is_repeatable(self) -> None:
        args = CHECK.build_parser().parse_args(
            ["--pci-bdf", "0000:17:00.0", "--pci-bdf", "0000:18:00.0"]
        )
        self.assertEqual(args.pci_bdf, ["0000:17:00.0", "0000:18:00.0"])
        self.assertIsNone(CHECK.build_parser().parse_args([]).pci_bdf)
        hugepages = CHECK.build_parser().parse_args(
            ["--hugepages-1g", "0:32", "--hugepages-1g", "1:16"]
        )
        self.assertEqual(hugepages.hugepages_1g, [(0, 32), (1, 16)])

        single_vm = CHECK.build_parser().parse_args(
            [
                "--single-vm-numa-node",
                "1",
                "--vm-vcpus",
                "32",
                "--vm-memory-mib",
                "32768",
                "--shared-cores-on-vm-node",
                "2",
                "--hugepages-1g",
                "0:0",
                "--hugepages-1g",
                "1:32",
            ]
        )
        self.assertEqual(single_vm.single_vm_numa_node, 1)
        self.assertEqual(single_vm.vm_vcpus, 32)
        self.assertEqual(single_vm.vm_memory_mib, 32768)
        self.assertEqual(single_vm.shared_cores_on_vm_node, 2)

    def test_nova_parser_preserves_sections_and_repeated_keys(self) -> None:
        options = CHECK.parse_nova_options(
            "[pci]\n"
            "device_spec = {\"address\": \"0000:17:00.0\"}\n"
            "device_spec = {\"address\": \"0000:18:00.0\"}\n"
            "report_in_placement = true\n"
            "[filter_scheduler]\npci_in_placement = false\n"
        )
        self.assertEqual(
            [option.section for option in options if option.key == "device_spec"],
            ["pci", "pci"],
        )
        self.assertEqual(
            [option.value for option in options if option.key == "report_in_placement"],
            ["true"],
        )

    def _multi_guide(self, targets, gpu=None) -> dict:
        records = [CHECK.CpuRecord(c, 0, 0, c) for c in range(8)]
        plans = CHECK.calculate_plan(
            records, {0: 65536}, 1, 0, 8192, 0, {0: 32}
        )
        rows = CHECK.guide_rows(
            plans, None, "debian", "intel_iommu=on", ("<VENDOR_ID>", "<PRODUCT_ID>"),
            None, False, "x", gpu, pci_targets=targets,
        )
        return {r.name.split(".")[0]: r for r in rows}

    def test_guide_covers_every_bdf_with_per_device_safety(self) -> None:
        ok = CHECK.PciTarget("0000:af:00.0", ("8086", "158a"), "type-PF", True, "isolated", "1")
        bad = CHECK.PciTarget("0000:af:00.1", ("8086", "158a"), "type-PF", False,
                              "0000:af:00.1 backs default-route interface eno1", "1")
        rows = self._multi_guide([ok, bad])
        self.assertIn("driverctl set-override 0000:af:00.0 vfio-pci", rows["9"].output)
        self.assertNotIn("set-override 0000:af:00.1", rows["9"].output)
        self.assertIn("BLOCKED: 0000:af:00.1 backs default-route interface eno1 [0000:af:00.1]", rows["9"].output)
        self.assertEqual(rows["9"].status, "WARN")
        self.assertEqual(rows["10"].status, "WARN")
        self.assertNotIn('"address": "0000:af:00.1"', rows["10"].output)
        self.assertIn("0000:af:00.1", rows["10"].output)
        self.assertIn("do not apply the stanza", rows["10"].output)
        self.assertIn("alias=pci_8086_158a_pf:1", rows["11"].output)
        self.assertIn("lspci -ks 0000:af:00.1", rows["12"].output)

    def test_same_kind_devices_share_alias_with_count(self) -> None:
        a = CHECK.PciTarget("0000:af:00.0", ("8086", "158a"), "type-PF", True, "ok", "1")
        b = CHECK.PciTarget("0000:af:00.1", ("8086", "158a"), "type-PF", True, "ok", "1")
        rows = self._multi_guide([a, b])
        self.assertEqual(rows["10"].status, "INFO")
        self.assertEqual(rows["10"].output.count("alias = "), 1)
        self.assertIn("pci_passthrough:alias=pci_8086_158a_pf:2", rows["11"].output)
        self.assertIn("local to host NUMA node 1", rows["11"].output)
        self.assertIn("Controller nova.conf", rows["11"].output)
        self.assertIn("enabled_filters = <EXISTING_FILTERS>,PciPassthroughFilter", rows["11"].output)
        self.assertIn("Flavor example:", rows["11"].output)

    def test_single_vm_guide_uses_exact_capacity_and_shared_emulators(self) -> None:
        records = []
        for node in (0, 1):
            for core in range(4):
                records.extend(
                    [
                        CHECK.CpuRecord(node * 8 + core, node, node, core),
                        CHECK.CpuRecord(node * 8 + 4 + core, node, node, core),
                    ]
                )
        plans = CHECK.calculate_single_vm_numa_plan(
            records,
            {0: 32768, 1: 32768},
            1,
            1,
            8192,
            0,
            {0: 0, 1: 16},
        )
        target = CHECK.PciTarget(
            "0000:af:00.0", ("8086", "158a"), "type-PF", True, "ok", "1"
        )
        rows = CHECK.guide_rows(
            plans,
            None,
            "debian",
            "intel_iommu=on",
            ("<VENDOR_ID>", "<PRODUCT_ID>"),
            None,
            False,
            "x",
            pci_targets=[target],
            single_vm_numa_node=1,
        )
        indexed = {row.name.split(".")[0]: row for row in rows}

        self.assertIn("--vcpus 6 --ram 16384", indexed["11"].output)
        self.assertIn("hw:numa_nodes=1", indexed["11"].output)
        self.assertIn(
            "hw:emulator_threads_policy=share", indexed["11"].output
        )
        self.assertIn("cpu_shared_set = 8,12", indexed["10"].output)
        self.assertIn("nodeset=1", indexed["12"].output)

    def test_distinct_kinds_get_distinct_aliases_and_numa_span_note(self) -> None:
        a = CHECK.PciTarget("0000:af:00.0", ("8086", "158a"), "type-PF", True, "ok", "1")
        b = CHECK.PciTarget(
            "0000:17:00.0", ("10de", "2204"), "type-PCI", True, "ok", "0", "gpu"
        )
        rows = self._multi_guide([a, b])
        self.assertIn(
            "pci_passthrough:alias=pci_8086_158a_pf:1,gpu_10de_2204_pci:1",
            rows["11"].output,
        )
        self.assertIn("Two-node VM using dedicated CPUs and hugepages", rows["11"].output)

    def test_gpu_owned_slot_is_blocked_per_target(self) -> None:
        gpu = CHECK.GpuPrestate(True, ("0000:17:00.0",), True)
        a = CHECK.PciTarget("0000:17:00.0", ("10de", "2204"), "type-PCI", True, "ok", "0")
        rows = self._multi_guide([a], gpu)
        self.assertIn("already bound to vfio-pci for GPU passthrough", rows["9"].output)

    def test_ubuntu_omits_tuned_and_rocky_recommends_it(self) -> None:
        ubuntu = self._guide_text("debian", CHECK.GpuPrestate(False, (), False))
        rocky = self._guide_text("rhel", CHECK.GpuPrestate(False, (), False))
        self.assertIn("apt-get install -y driverctl irqbalance", ubuntu)
        self.assertNotIn("apt-get install -y tuned", ubuntu)
        self.assertIn("Ubuntu 24.04: no tuned profile is prescribed", ubuntu)
        self.assertIn("dnf install -y tuned driverctl irqbalance", rocky)
        self.assertIn("tuned-adm active", rocky)

    def test_cpu_isolation_consistency_detects_host_cpu_overlap(self) -> None:
        plan = CHECK.NodePlan(
            0, 4, 1, 0, 3, 32768, 4096, (0,), (), (1, 2, 3), 16, 0
        )
        rows = {row.name: row for row in CHECK.cpu_isolation_rows(
            "isolcpus=managed_irq,0-3 nohz_full=1-3 rcu_nocbs=1-3", [plan]
        )}
        self.assertEqual(rows["isolcpus"].status, "FAIL")
        self.assertEqual(rows["nohz_full"].status, "OK")
        self.assertEqual(rows["rcu_nocbs"].status, "OK")

    def test_discovers_multiple_nvidia_gpus_using_lspci_numa(self) -> None:
        inventory = (
            "0000:17:00.0 3D controller [0302]: NVIDIA Device [10de:2330]\n"
            "\tKernel driver in use: vfio-pci\n"
            "0000:65:00.0 VGA compatible controller [0300]: NVIDIA Device [10de:2235]\n"
            "\tKernel driver in use: vfio-pci\n"
            "0000:af:00.0 Ethernet controller [0200]: Example NIC [8086:158a]"
        )

        def command(args, timeout=CHECK.COMMAND_TIMEOUT):
            if args[:2] == ["lspci", "-Dnnk"]:
                return CHECK.CommandResult(tuple(args), 0, inventory, "")
            if args[:2] == ["lspci", "-Dvv"]:
                node = "0" if args[-1] == "0000:17:00.0" else "1"
                return CHECK.CommandResult(tuple(args), 0, f"NUMA node: {node}", "")
            return CHECK.CommandResult(tuple(args), 1, "", "unexpected")

        with patch.object(CHECK, "run_command", side_effect=command), \
                patch.object(CHECK, "read_pci_numa_node", side_effect=["0", "1"]), \
                patch.object(CHECK, "_iommu_group_details", side_effect=[("10", ("0000:17:00.0",)), ("20", ("0000:65:00.0",))]), \
                patch.object(CHECK, "_pci_driver", return_value="vfio-pci"):
            gpus = CHECK.collect_nvidia_gpu_targets()

        self.assertEqual([gpu.numa_node for gpu in gpus], ["0", "1"])
        self.assertTrue(all(gpu.safe and gpu.kind == "gpu" for gpu in gpus))
        # Only the BDF token is stripped; a domain-qualified BDF contains colons itself.
        self.assertEqual(gpus[0].description, "3D controller [0302]: NVIDIA Device [10de:2330]")

    def test_no_nvidia_gpu_produces_no_gpu_targets(self) -> None:
        inventory = "0000:af:00.0 Ethernet controller [0200]: Example NIC [8086:158a]"
        response = CHECK.CommandResult(("lspci", "-Dnnk"), 0, inventory, "")
        with patch.object(CHECK, "run_command", return_value=response):
            self.assertEqual(CHECK.collect_nvidia_gpu_targets(), [])

    def test_cross_numa_gpu_nic_recommends_two_node_flavor_and_alternatives(self) -> None:
        plans = [
            CHECK.NodePlan(0, 8, 1, 0, 7, 65536, 8192, (0,), (), tuple(range(1, 8)), 32, 0),
            CHECK.NodePlan(1, 8, 1, 0, 7, 65536, 8192, (8,), (), tuple(range(9, 16)), 32, 0),
        ]
        nic = CHECK.PciTarget("0000:af:00.0", ("8086", "158a"), "type-PF", True, "ok", "1")
        gpu = CHECK.PciTarget("0000:17:00.0", ("10de", "2330"), "type-PCI", True, "ok", "0", "gpu")
        rows = CHECK.guide_rows(
            plans, None, "debian", "intel_iommu=on", ("<VENDOR_ID>", "<PRODUCT_ID>"),
            None, False, "x", pci_targets=[nic], nvidia_gpus=[gpu],
        )
        text = "\n".join(row.output for row in rows)
        self.assertIn("hw:numa_nodes=2", text)
        self.assertIn("pci_passthrough:alias=pci_8086_158a_pf:1,gpu_10de_2330_pci:1", text)
        self.assertIn("ALTERNATIVE:", text)
        self.assertIn("Two-node VM using dedicated CPUs and hugepages from NUMA 0 and NUMA 1", text)
        self.assertIn("ALTERNATIVE — GPU locality:", text)
        self.assertIn("Single-node VM on NUMA 0", text)
        self.assertIn("GPU policy=required; NIC policy=preferred", text)
        self.assertIn("ALTERNATIVE — NIC locality:", text)
        self.assertIn("Single-node VM on NUMA 1", text)
        self.assertIn("NIC policy=required; GPU policy=preferred", text)
        self.assertEqual(text.count("Implication 1:"), 3)
        self.assertEqual(text.count("Implication 2:"), 3)
        self.assertIn('"name": "gpu_10de_2330_pci"', text)
        self.assertIn('"name": "pci_8086_158a_pf"', text)
        self.assertIn("Flavor properties: hw:numa_nodes=2", text)
        self.assertEqual(text.count("Flavor properties: hw:numa_nodes=1"), 2)
        self.assertIn('"numa_policy": "preferred"', text)
        self.assertIn("benchmark before selecting", text)


class ReviewConcernTests(unittest.TestCase):
    """Regression tests for the isolcpus, irqbalance, ordering, IPv6, label and GPU-BDF fixes."""

    PLAN = CHECK.NodePlan(0, 4, 1, 0, 3, 32768, 4096, (0,), (), (1, 2, 3), 16, 0)

    def _isolcpus_row(self, value: str):
        rows = {r.name: r for r in CHECK.cpu_isolation_rows(f"isolcpus={value}", [self.PLAN])}
        return rows["isolcpus"]

    def test_isolcpus_requires_explicit_domain_flag(self) -> None:
        ok = self._isolcpus_row("domain,managed_irq,1-3")
        self.assertEqual(ok.status, "OK")
        no_domain = self._isolcpus_row("managed_irq,1-3")
        self.assertEqual(no_domain.status, "WARN")
        self.assertIn("domain flag is absent", no_domain.output)

    def test_isolcpus_without_flag_list_only_misses_managed_irq(self) -> None:
        bare = self._isolcpus_row("1-3")
        self.assertEqual(bare.status, "WARN")
        self.assertIn("managed_irq flag is absent", bare.output)
        self.assertNotIn("domain flag", bare.output)
        no_managed = self._isolcpus_row("domain,1-3")
        self.assertIn("managed_irq flag is absent", no_managed.output)

    def test_rhel_rollback_removes_the_domain_form(self) -> None:
        records = [CHECK.CpuRecord(c, 0, 0, c) for c in range(8)]
        plans = CHECK.calculate_plan(records, {0: 65536}, 1, 0, 8192, 0, {0: 32})
        text = "\n".join(r.output for r in CHECK.guide_rows(
            plans, None, "rhel", "intel_iommu=on", ("8086", "1572"), None, False, "x"))
        self.assertIn('--remove-args="isolcpus=domain,managed_irq,1-7', text)

    def test_cpu_hex_mask(self) -> None:
        self.assertEqual(CHECK.cpu_hex_mask({0, 1, 4}), "13")
        self.assertEqual(CHECK.cpu_hex_mask(range(1, 8)), "fe")
        self.assertEqual(CHECK.cpu_hex_mask({32}), "100000000")
        self.assertEqual(CHECK.cpu_hex_mask([]), "0")

    def test_irq_step_supports_old_and_new_irqbalance(self) -> None:
        records = [CHECK.CpuRecord(c, 0, 0, c) for c in range(8)]
        plans = CHECK.calculate_plan(records, {0: 65536}, 1, 0, 8192, 0, {0: 32})
        step5 = next(r for r in CHECK.guide_rows(
            plans, None, "debian", "intel_iommu=on", ("8086", "1572"), None, False, "x")
            if r.name.startswith("5."))
        self.assertIn("IRQ_KEY=IRQBALANCE_BANNED_CPULIST; IRQ_VAL=1-7", step5.output)
        self.assertIn("IRQ_KEY=IRQBALANCE_BANNED_CPUS; IRQ_VAL=fe", step5.output)
        self.assertIn("irqbalance --version", step5.output)

    def test_hugepage_verification_follows_the_reboot_step(self) -> None:
        records = [CHECK.CpuRecord(c, 0, 0, c) for c in range(8)]
        plans = CHECK.calculate_plan(records, {0: 65536}, 1, 0, 8192, 0, {0: 32})
        names = [r.name for r in CHECK.guide_rows(
            plans, None, "debian", "intel_iommu=on", ("8086", "1572"), None, False, "x")]
        reboot = next(i for i, n in enumerate(names) if n.startswith("12. "))
        verify = next(i for i, n in enumerate(names) if n.startswith("12a. "))
        self.assertGreater(verify, reboot)
        self.assertFalse(any(n.startswith("4a.") for n in names))

    def _host_use(self, ipv6_addresses: str, ipv6_routes: str) -> list[str]:
        calls: list[list[str]] = []

        def command(args, timeout=CHECK.COMMAND_TIMEOUT):
            calls.append(list(args))
            if args[1] == "-6" and "address" in args:
                # Real `ip` honours the scope filter, so link-local lines never appear here.
                self.assertEqual(args[-2:], ["scope", "global"])
                return CHECK.CommandResult(tuple(args), 0, ipv6_addresses, "")
            if args[1] == "-6" and "route" in args:
                return CHECK.CommandResult(tuple(args), 0, ipv6_routes, "")
            return CHECK.CommandResult(tuple(args), 0, "", "")

        with patch.object(CHECK, "run_command", side_effect=command), \
                patch.object(CHECK.Path, "exists", return_value=False), \
                patch.object(CHECK.Path, "iterdir", return_value=iter(())):
            return CHECK.interface_host_use_reasons("eth9")

    def test_ipv6_link_local_is_not_host_use(self) -> None:
        link_local_route = "fe80::/64 proto kernel metric 256 pref medium"
        self.assertEqual(self._host_use("", link_local_route), [])

    def test_ipv6_global_address_or_route_is_host_use(self) -> None:
        reasons = self._host_use(
            "2: eth9 inet6 2001:db8::5/64 scope global", "2001:db8::/64 proto ra metric 1024"
        )
        self.assertIn("eth9 has IPv6 addresses", reasons)
        self.assertIn("eth9 has IPv6 routes", reasons)

    def test_split_pci_selection_routes_gpu_bdfs_away_from_nic_path(self) -> None:
        gpu = CHECK.PciTarget(
            "0000:65:00.0", ("10de", "2330"), "type-PCI", True, "ok", "1", "gpu", "GPU"
        )
        nics, gpus = CHECK.split_pci_selection(["0000:65:00.0", "0000:17:00.0"], [gpu])
        self.assertEqual(nics, ["0000:17:00.0"])
        self.assertEqual(gpus, ["0000:65:00.0"])
        self.assertEqual(CHECK.split_pci_selection(["0000:17:00.0"], []), (["0000:17:00.0"], []))


class SingleVmPreviewTests(unittest.TestCase):
    """Remote-device guidance and NIC+GPU preview rendering in single-VM mode."""

    NIC_OK, NIC_BLOCKED = "0000:b1:00.0", "0000:03:00.0"

    @staticmethod
    def _gpu(node: str, safe: bool):
        return CHECK.PciTarget(
            "0000:65:00.0", ("10de", "2330"), "type-PCI", safe,
            "ok" if safe else "driver is nvidia, not vfio-pci", node, "gpu", "GPU",
        )

    def _kwargs(self, targets, gpus, vm_vcpus=None) -> dict:
        records = []
        for node in (0, 1):
            for core in range(4):
                base = node * 4 + core
                records += [CHECK.CpuRecord(base, node, node, base), CHECK.CpuRecord(base + 8, node, node, base)]
        plans = CHECK.calculate_single_vm_numa_plan(
            records, {0: 65536, 1: 65536}, 1, 2, 8192, 0, {0: 0, 1: 50}
        )
        return dict(
            plans=plans, pci_bdf=None, os_family="rhel", iommu_arg="intel_iommu=on",
            pci_ids=("<VENDOR_ID>", "<PRODUCT_ID>"), pci_device_type=None,
            pci_binding_safe=False, pci_binding_reason="x", pci_targets=targets,
            single_vm_numa_node=1, vm_vcpus=vm_vcpus, vm_memory_mib=None, nvidia_gpus=gpus,
        )

    def _step11(self, **kwargs):
        return next(r for r in CHECK.guide_rows(**kwargs) if r.name.startswith("11."))

    def test_remote_nic_only_offers_rerun_on_the_device_node(self) -> None:
        nic = CHECK.PciTarget("0000:17:00.0", ("8086", "1593"), "type-PF", True, "ok", "0")
        row = self._step11(**self._kwargs([nic], []))
        self.assertEqual(row.status, "WARN")
        self.assertIn("OPTION A", row.output)
        self.assertIn("Re-run with --single-vm-numa-node 0", row.output)
        self.assertNotIn("ALTERNATIVE", row.output)

    def test_split_node_devices_only_offer_preferred_policy(self) -> None:
        nic = CHECK.PciTarget("0000:17:00.0", ("8086", "1593"), "type-PF", True, "ok", "0")
        row = self._step11(**self._kwargs([nic], [self._gpu("1", True)]))
        self.assertIn("Not available: the selected devices sit on different NUMA nodes", row.output)
        self.assertIn('"numa_policy": "preferred", "name": "pci_8086_1593_pf"', row.output)
        self.assertIn('"numa_policy": "required", "name": "gpu_10de_2330_pci"', row.output)
        self.assertNotIn("ALTERNATIVE", row.output)

    def test_local_devices_keep_info_status_and_no_options(self) -> None:
        nic = CHECK.PciTarget("0000:b1:00.0", ("8086", "1593"), "type-PF", True, "ok", "1")
        row = self._step11(**self._kwargs([nic], []))
        self.assertEqual(row.status, "INFO")
        self.assertNotIn("OPTION A", row.output)

    def _previews(self, selected, targets, gpus, vm_vcpus=2):
        inventory = [
            CHECK.result(self.NIC_BLOCKED, "WARN", "NUMA node: 0\nBlocked: bond0 has IPv4 addresses"),
            CHECK.result(self.NIC_OK, "OK", "Selected for passthrough: no"),
            CHECK.result("driverctl overrides", "INFO", "none"),
        ]
        safety = {self.NIC_OK: (True, "ok"), self.NIC_BLOCKED: (False, "bond0 has IPv4 addresses")}
        with patch.object(CHECK, "pci_binding_safety", side_effect=lambda b: safety[b]), \
                patch.object(CHECK, "lookup_pci_ids", return_value=("8086", "1593")), \
                patch.object(CHECK, "detect_pci_device_type", return_value="type-PF"), \
                patch.object(CHECK, "read_pci_numa_node", return_value="1"):
            return CHECK.nic_gpu_preview_rows(
                inventory, selected, targets, gpus, self._kwargs(targets, gpus, vm_vcpus)
            )

    def test_previews_skip_blocked_nics_and_honour_requested_vcpus(self) -> None:
        previews = self._previews([], None, [self._gpu("1", False)])
        self.assertEqual([p.name for p in previews], [self.NIC_OK])
        self.assertIn("--vcpus 2 ", previews[0].output)
        self.assertIn("GPU(s) not vfio-bound yet, shown as if ready: 0000:65:00.0", previews[0].output)

    def test_previews_never_render_a_blocked_nic_even_when_selected(self) -> None:
        self.assertEqual(self._previews([self.NIC_BLOCKED], None, [self._gpu("1", False)]), [])

    def test_previews_skip_the_layout_the_main_guide_already_renders(self) -> None:
        selected = CHECK.PciTarget(self.NIC_OK, ("8086", "1593"), "type-PF", True, "ok", "1")
        self.assertEqual(self._previews([self.NIC_OK], [selected], [self._gpu("1", True)]), [])
        # A GPU that is not ready still gets a preview so the operator sees the gap.
        self.assertEqual(
            [p.name for p in self._previews([self.NIC_OK], [selected], [self._gpu("1", False)])],
            [self.NIC_OK],
        )


class DiscoveryAndPlacementTests(unittest.TestCase):
    """lspci-driven NIC/GPU discovery, detail rows and NUMA placement recommendations."""

    @staticmethod
    def _nic(bdf, node, safe=True, reason="ok"):
        return CHECK.PciTarget(bdf, ("8086", "1593"), "type-PF", safe, reason, node, "nic", "NIC", "ice", "group 1: x", "0/8")

    @staticmethod
    def _gpu(bdf, node, safe=True):
        return CHECK.PciTarget(bdf, ("10de", "2330"), "type-PCI", safe, "ok", node, "gpu", "GPU", "vfio-pci", "group 2: y")

    @staticmethod
    def _plans(dedicated_nodes=(0, 1)):
        return [
            CHECK.NodePlan(n, 8, 1, 0, 7 if n in dedicated_nodes else 0, 65536, 8192, (0,), (),
                           (1, 2, 3) if n in dedicated_nodes else (), 32, 0)
            for n in (0, 1)
        ]

    def _text(self, rows) -> str:
        return "\n".join(f"{r.name}|{r.status}|{r.output}" for r in rows)

    def test_collect_nic_targets_reads_ids_driver_numa_and_readiness(self) -> None:
        inventory = (
            "0000:17:00.0 Ethernet controller [0200]: Example NIC [8086:1593]\n"
            "\tKernel driver in use: ice\n"
            "0000:18:00.0 Network controller [0280]: Example Wi-Fi [8086:2723]\n"
            "0000:65:00.0 3D controller [0302]: NVIDIA Device [10de:2330]"
        )
        response = CHECK.CommandResult(("lspci",), 0, inventory, "")
        safety = {"0000:17:00.0": (True, "isolated"), "0000:18:00.0": (False, "bond0 has IPv4 addresses")}
        with patch.object(CHECK, "run_command", return_value=response), \
                patch.object(CHECK, "pci_binding_safety", side_effect=lambda b: safety[b]), \
                patch.object(CHECK, "_pci_driver", return_value="unbound"), \
                patch.object(CHECK, "_iommu_group_details", return_value=("7", ("0000:17:00.0",))), \
                patch.object(CHECK, "detect_pci_device_type", return_value="type-PF"), \
                patch.object(CHECK, "read_pci_numa_node", side_effect=["1", "0"]), \
                patch.object(CHECK, "read_text", return_value=None):
            nics = CHECK.collect_nic_targets()
        self.assertEqual([n.bdf for n in nics], ["0000:17:00.0", "0000:18:00.0"])
        self.assertEqual((nics[0].ids, nics[0].numa_node, nics[0].driver), (("8086", "1593"), "1", "ice"))
        self.assertEqual(nics[1].driver, "unbound")
        self.assertEqual((nics[0].safe, nics[1].safe), (True, False))
        self.assertEqual(nics[0].description, "Ethernet controller [0200]: Example NIC [8086:1593]")
        self.assertEqual(nics[0].sriov, "0/0")

    def test_collect_nic_targets_tolerates_missing_lspci(self) -> None:
        with patch.object(CHECK, "run_command", return_value=CHECK.CommandResult(("lspci",), 127, "", "x")):
            self.assertEqual(CHECK.collect_nic_targets(), [])

    def test_auto_select_prefers_safe_nics_and_honours_single_vm_node(self) -> None:
        nics = [self._nic("a", "0"), self._nic("b", "1"), self._nic("c", "1", safe=False)]
        self.assertEqual(CHECK.auto_select_nic_bdfs(nics), ["a", "b"])
        self.assertEqual(CHECK.auto_select_nic_bdfs(nics, 1), ["b"])
        self.assertEqual(CHECK.auto_select_nic_bdfs(nics, 5), [])

    def test_auto_pci_conflicts_with_pci_bdf(self) -> None:
        with patch.object(sys, "argv", ["x", "--auto-pci", "--pci-bdf", "0000:17:00.0"]), \
                contextlib.redirect_stderr(io.StringIO()) as captured:
            with self.assertRaises(SystemExit) as raised:
                CHECK.main()
        self.assertIn("mutually exclusive", captured.getvalue())
        self.assertEqual(raised.exception.code, 2)

    def test_device_rows_show_details_and_capacity(self) -> None:
        text = self._text(CHECK.pci_device_rows(
            [self._gpu("0000:65:00.0", "0"), self._nic("0000:17:00.0", "1")], self._plans()))
        for expected in ("NVIDIA GPU: GPU", "NIC: NIC", "PCI IDs: 10de:2330", "Nova device type: type-PF",
                         "Driver in use: ice", "NUMA node: 1", "IOMMU: group 1: x",
                         "SR-IOV VFs (enabled/total): 0/8", "Passthrough readiness: ok",
                         "Dedicated CPUs on node 1: 1-3"):
            self.assertIn(expected, text)

    def test_device_rows_warn_when_blocked_or_node_has_no_pinned_capacity(self) -> None:
        rows = CHECK.pci_device_rows(
            [self._nic("a", "0", safe=False, reason="bond0 has IPv4 addresses"), self._nic("b", "1")],
            self._plans(dedicated_nodes=(0,)))
        self.assertEqual([r.status for r in rows], ["WARN", "WARN"])
        self.assertIn("NUMA node 1 has no dedicated CPUs", rows[1].output)
        self.assertEqual(CHECK.pci_device_rows([], self._plans())[0].status, "WARN")

    def test_per_node_placement_uses_one_device_group_per_line(self) -> None:
        rows = CHECK.numa_placement_recommendation(
            [self._gpu("0000:5e:00.0", "0")],
            [self._nic("0000:af:00.0", "1", safe=False, reason="in use"), self._nic("0000:af:00.1", "1", safe=False, reason="in use")],
            self._plans())
        text = rows[0].output
        self.assertIn(
            "NUMA node 0:\n      GPU:         0000:5e:00.0\n      NIC ready:   -\n      NIC in use:  -\n", text)
        self.assertIn(
            "NUMA node 1:\n      GPU:         -\n      NIC ready:   -\n"
            "      NIC in use:  0000:af:00.0, 0000:af:00.1\n", text)
        self.assertIn("      Pinned CPUs: 3 dedicated logical CPUs (1-3)", text)

    def test_colocated_gpu_and_nic_recommend_that_node(self) -> None:
        rows = CHECK.numa_placement_recommendation(
            [self._gpu("g", "1")], [self._nic("n", "1"), self._nic("o", "0")], self._plans())
        text = self._text(rows)
        self.assertIn("Option 1 (recommended)|OK|Placement : Single NUMA domain on node 1", text)
        self.assertIn("--single-vm-numa-node 1", text)
        self.assertIn("left out (NIC o, node 0): not on this node", text)
        self.assertIn("hw:numa_nodes=1", text)
        self.assertNotIn("Multi NUMA domain", text)

    def test_split_nodes_offer_multi_domain_first_then_single_domain_alternatives(self) -> None:
        rows = CHECK.numa_placement_recommendation(
            [self._gpu("g", "0")],
            [self._nic("n", "1"), self._nic("busy", "0", safe=False, reason="in use")],
            self._plans())
        text = self._text(rows)
        self.assertIn("Option 1 (recommended) (matches this run)|OK|Placement : Multi NUMA domain across nodes 0, 1", text)
        self.assertIn("omit --single-vm-numa-node", text)
        self.assertIn("hw:numa_nodes=2", text)
        self.assertIn("Option 2|WARN|Placement : Single NUMA domain on node 0", text)
        self.assertIn("Option 3|WARN|Placement : Single NUMA domain on node 1", text)
        self.assertIn("Best locality|INFO|NIC(s) busy sit on the GPU's node", text)

    def test_multi_domain_keeps_required_but_single_domain_relaxes_remote_alias(self) -> None:
        gpu, nic = self._gpu("g", "0"), self._nic("n", "1")
        options = CHECK.placement_options([gpu, nic])
        multi, gpu_local, nic_local = options
        self.assertEqual(dict(multi.policy), {"g": "required", "n": "required"})
        self.assertEqual(dict(gpu_local.policy), {"g": "required", "n": "preferred"})
        self.assertEqual(dict(nic_local.policy), {"g": "preferred", "n": "required"})
        self.assertEqual((multi.single_node, gpu_local.single_node, nic_local.single_node), (None, "0", "1"))
        self.assertEqual([o.recommended for o in options], [True, False, False])

    def test_single_node_selection_has_one_option_with_required_policy(self) -> None:
        options = CHECK.placement_options([self._gpu("g", "1"), self._nic("n", "1")])
        self.assertEqual(len(options), 1)
        self.assertEqual(set(dict(options[0].policy).values()), {"required"})
        self.assertEqual(CHECK.placement_options([]), [])

    def test_unknown_node_device_is_always_preferred(self) -> None:
        options = CHECK.placement_options([self._gpu("g", "1"), self._nic("n", "-1")])
        self.assertEqual(dict(options[0].policy), {"g": "required", "n": "preferred"})

    def test_exact_selection_renders_aliases_counts_and_flavor_for_the_combination(self) -> None:
        gpu = self._gpu("0000:5e:00.0", "0")
        nics = [self._nic("0000:af:00.0", "1"), self._nic("0000:af:00.1", "1")]
        rows = CHECK.numa_placement_recommendation(
            [gpu], nics, self._plans(), selected_gpus=[gpu], selected_nics=nics,
            context=CHECK.PlacementContext(thread_property=" --property hw:cpu_thread_policy=require", shared_cpus=True))
        text = self._text(rows)
        multi = next(r for r in rows if r.name.startswith("Option 1")).output
        self.assertIn("Selected devices|INFO|Exact combination requested", text)
        self.assertIn("GPU: 0000:5e:00.0 (node 0)", text)
        self.assertIn("NIC: 0000:af:00.0 (node 1), 0000:af:00.1 (node 1)", text)
        # Both NICs share one alias, so the flavor asks for two of it; device_spec limits the pool.
        self.assertIn("pci_passthrough:alias=gpu_10de_2330_pci:1,pci_8086_1593_pf:2", multi)
        self.assertEqual(multi.count('device_spec = {"address"'), 3)
        self.assertIn('"numa_policy": "required", "name": "pci_8086_1593_pf"', multi)
        self.assertIn("--property hw:numa_nodes=2", multi)
        self.assertIn("--property hw:cpu_thread_policy=require", multi)
        self.assertIn("--property hw:emulator_threads_policy=share", multi)
        gpu_local = next(r for r in rows if r.name.startswith("Option 2")).output
        self.assertIn('"numa_policy": "preferred", "name": "pci_8086_1593_pf"', gpu_local)
        self.assertIn("--property hw:numa_nodes=1", gpu_local)

    def test_unready_devices_are_listed_as_blockers_in_the_option(self) -> None:
        gpu = self._gpu("g", "1", safe=False)
        nic = self._nic("n", "1")
        gpu = CHECK.replace(gpu, reason="driver is nvidia, not vfio-pci")
        rows = CHECK.numa_placement_recommendation(
            [gpu], [nic], self._plans(), selected_gpus=[gpu], selected_nics=[nic])
        option = next(r for r in rows if r.name.startswith("Option 1"))
        self.assertEqual(option.status, "WARN")
        self.assertIn("Readiness : BLOCKED until resolved, do not apply yet:", option.output)
        self.assertIn("- g: driver is nvidia, not vfio-pci", option.output)
        self.assertIn("# NOT READY (driver is nvidia, not vfio-pci)", option.output)

    def test_flavor_uses_the_validated_vm_size_only_on_the_sized_node(self) -> None:
        gpu, nic = self._gpu("g", "1"), self._nic("n", "1")
        rows = CHECK.numa_placement_recommendation(
            [gpu], [nic], self._plans(dedicated_nodes=(1,)), single_vm_numa_node=1,
            context=CHECK.PlacementContext(vcpus="8", memory_mib="65536", sized_for_node=1))
        option = next(r for r in rows if r.name.startswith("Option 1")).output
        self.assertIn("--vcpus 8 --ram 65536", option)
        self.assertNotIn("re-run with this flag", option)
        other = CHECK.numa_placement_recommendation(
            [gpu], [nic], self._plans(), single_vm_numa_node=0,
            context=CHECK.PlacementContext(vcpus="8", memory_mib="65536", sized_for_node=0))
        text = next(r for r in other if r.name.startswith("Option 1")).output
        self.assertIn("--vcpus <VCPUS> --ram <RAM_MIB>", text)
        self.assertIn("this run is sized for node 0; re-run with this flag", text)

    def test_option_matching_the_run_is_labelled_and_ok_when_ready(self) -> None:
        gpu, nic = self._gpu("g", "0"), self._nic("n", "1")
        rows = CHECK.numa_placement_recommendation(
            [gpu], [nic], self._plans(dedicated_nodes=(1,)), single_vm_numa_node=1,
            selected_gpus=[gpu], selected_nics=[nic])
        names = {r.name: r.status for r in rows}
        self.assertEqual(names["Option 3 (matches this run)"], "OK")
        self.assertEqual(names["Option 1 (recommended)"], "WARN")  # multi-domain needs a different run
        self.assertEqual(names["Option 2"], "WARN")

    def test_alias_shared_across_nodes_gets_a_note_and_relaxed_policy(self) -> None:
        gpu = self._gpu("g", "1")
        nics = [self._nic("a", "0"), self._nic("b", "1")]
        rows = CHECK.numa_placement_recommendation(
            [gpu], nics, self._plans(), selected_gpus=[gpu], selected_nics=nics)
        node1 = next(r for r in rows if r.output.startswith("Placement : Single NUMA domain on node 1")).output
        self.assertIn('"numa_policy": "preferred", "name": "pci_8086_1593_pf"', node1)
        self.assertIn("alias pci_8086_1593_pf spans nodes 0, 1", node1)

    def test_build_alias_names_prefix_and_placeholders(self) -> None:
        gpu = self._gpu("g", "0")
        nic = self._nic("n", "1")
        names = CHECK.build_alias_names({("10de", "2330", "type-PCI"): [gpu], ("8086", "1593", "type-PF"): [nic]})
        self.assertEqual(list(names.values()), ["gpu_10de_2330_pci", "pci_8086_1593_pf"])
        unknown = CHECK.build_alias_names({("<VENDOR_ID>", "<PRODUCT_ID>", "<t>"): [nic]})
        self.assertEqual(list(unknown.values()), ["<ALIAS_NAME>"])

    def test_single_vm_node_mismatch_is_flagged_with_better_node(self) -> None:
        rows = CHECK.numa_placement_recommendation(
            [self._gpu("g", "1")], [self._nic("n", "1")], self._plans(), single_vm_numa_node=0)
        text = self._text(rows)
        self.assertIn("--single-vm-numa-node check|WARN", text)
        self.assertIn("g (node 1), n (node 1)", text)
        self.assertIn("consider --single-vm-numa-node 1", text)
        ok = self._text(CHECK.numa_placement_recommendation(
            [self._gpu("g", "1")], [self._nic("n", "1")], self._plans(), single_vm_numa_node=1))
        self.assertIn("--single-vm-numa-node check|OK", ok)

    def test_unknown_numa_and_no_candidates_are_reported(self) -> None:
        text = self._text(CHECK.numa_placement_recommendation(
            [self._gpu("g", "-1")], [self._nic("n", "unknown")], self._plans()))
        self.assertIn("NUMA node unknown|WARN", text)
        self.assertNotIn("Option 1", text)
        none = self._text(CHECK.numa_placement_recommendation([], [], self._plans()))
        self.assertIn("No GPU or NIC to place", none)

    def test_single_candidate_kind_is_recommended(self) -> None:
        rows = CHECK.numa_placement_recommendation([self._gpu("g", "0")], [], self._plans())
        text = self._text(rows)
        self.assertIn("Option 1 (recommended)|OK|Placement : Single NUMA domain on node 0", text)
        self.assertIn("--single-vm-numa-node 0", text)

    def test_pci_bdf_list_parser_accepts_commas_spaces_and_normalizes(self) -> None:
        self.assertEqual(
            CHECK.parse_pci_bdf_list("0000:AF:00.1, 0000:af:00.0"), ["0000:af:00.1", "0000:af:00.0"])
        self.assertEqual(CHECK.parse_pci_bdf_list("0000:5e:00.0"), ["0000:5e:00.0"])
        with self.assertRaises(CHECK.argparse.ArgumentTypeError):
            CHECK.parse_pci_bdf_list("0000:af:00.0,af:00.1")
        with self.assertRaises(CHECK.argparse.ArgumentTypeError):
            CHECK.parse_pci_bdf_list(" , ")

    def test_pci_nic_and_pci_gpu_flags_parse_and_repeat(self) -> None:
        arguments = CHECK.build_parser().parse_args(
            ["--pci-nic", "0000:af:00.1,0000:af:00.0", "--pci-nic", "0000:37:00.0", "--pci-gpu", "0000:5e:00.0"])
        self.assertEqual(arguments.pci_nic, [["0000:af:00.1", "0000:af:00.0"], ["0000:37:00.0"]])
        self.assertEqual(arguments.pci_gpu, [["0000:5e:00.0"]])

    def test_auto_pci_conflicts_with_pci_nic_too(self) -> None:
        with patch.object(sys, "argv", ["x", "--auto-pci", "--pci-nic", "0000:af:00.0"]), \
                contextlib.redirect_stderr(io.StringIO()) as captured:
            with self.assertRaises(SystemExit):
                CHECK.main()
        self.assertIn("mutually exclusive", captured.getvalue())

    LSPCI_MIXED = (
        "0000:5e:00.0 Display controller [0380]: AMD Instinct [1002:740f]\n"
        "\tKernel driver in use: amdgpu\n"
        "0000:af:00.0 Infiniband controller [0207]: Example HCA [15b3:101b]\n"
        "0000:17:00.0 3D controller [0302]: NVIDIA Device [10de:2330]\n"
        "\tKernel driver in use: nvidia\n"
        "0000:18:00.0 VGA compatible controller [0300]: Example Aspeed [1a03:2000]"
    )

    def _lspci(self):
        response = CHECK.CommandResult(("lspci",), 0, self.LSPCI_MIXED, "")
        return patch.object(CHECK, "run_command", return_value=response)

    def test_gpu_bdfs_are_nvidia_only_and_nic_bdfs_accept_any_class(self) -> None:
        with self._lspci(), \
                patch.object(CHECK, "read_pci_numa_node", return_value="0"), \
                patch.object(CHECK, "_iommu_group_details", return_value=("3", ("x",))), \
                patch.object(CHECK, "_pci_driver", return_value="vfio-pci"), \
                patch.object(CHECK, "pci_binding_safety", return_value=(True, "ok")), \
                patch.object(CHECK, "detect_pci_device_type", return_value="type-PCI"), \
                patch.object(CHECK, "read_text", return_value=None):
            amd_requested = CHECK.collect_nvidia_gpu_targets(bdfs=["0000:5E:00.0"])
            nvidia_requested = CHECK.collect_nvidia_gpu_targets(bdfs=["0000:17:00.0", "0000:5e:00.0"])
            nics = CHECK.collect_nic_targets(bdfs=["0000:af:00.0"])
            discovered = CHECK.collect_nvidia_gpu_targets()
        self.assertEqual(amd_requested, [])
        self.assertEqual([g.bdf for g in nvidia_requested], ["0000:17:00.0"])
        self.assertEqual([(n.bdf, n.ids) for n in nics], [("0000:af:00.0", ("15b3", "101b"))])
        self.assertEqual([g.bdf for g in discovered], ["0000:17:00.0"])

    def test_collect_all_gpus_lists_every_vendor_with_support_flag(self) -> None:
        with self._lspci(), patch.object(CHECK, "read_pci_numa_node", return_value="1"), \
                patch.object(CHECK, "_pci_driver", return_value="unbound"):
            gpus = CHECK.collect_all_gpus()
        self.assertEqual([g.bdf for g in gpus], ["0000:5e:00.0", "0000:17:00.0", "0000:18:00.0"])
        self.assertEqual([g.safe for g in gpus], [False, True, False])
        self.assertEqual(gpus[0].reason, CHECK.NVIDIA_ONLY_MESSAGE)
        self.assertEqual((gpus[0].driver, gpus[1].driver, gpus[2].driver), ("amdgpu", "nvidia", "unbound"))
        self.assertEqual(CHECK.NVIDIA_ONLY_MESSAGE, "Only NVIDIA GPUs are supported with PCD in this release.")

    def test_drop_unsupported_gpu_bdfs(self) -> None:
        amd = CHECK.PciTarget("0000:5e:00.0", ("1002", "740f"), "type-PCI", False, "x", "0", "gpu")
        kept, ignored = CHECK.drop_unsupported_gpu_bdfs(["0000:5e:00.0", "0000:af:00.0"], [amd])
        self.assertEqual((kept, ignored), (["0000:af:00.0"], ["0000:5e:00.0"]))

    def test_gpu_listing_comments_on_non_nvidia_gpus_only(self) -> None:
        amd = CHECK.PciTarget("0000:5e:00.0", ("1002", "740f"), "type-PCI", False, "x", "0", "gpu", "AMD", "amdgpu")
        nvidia = CHECK.PciTarget("0000:17:00.0", ("10de", "2330"), "type-PCI", True, "x", "1", "gpu", "NV", "nvidia")
        rows = {r.name: r for r in CHECK.gpu_listing_rows([amd, nvidia])}
        self.assertEqual(rows["0000:5e:00.0"].status, "WARN")
        self.assertIn("Nvidia GPUs are supported with PCD in this release; this GPU is not", rows["0000:5e:00.0"].output)
        self.assertEqual(rows["0000:17:00.0"].status, "OK")
        self.assertNotIn("this GPU is not", rows["0000:17:00.0"].output)
        self.assertEqual(CHECK.gpu_listing_rows([])[0].status, "WARN")

    def test_nic_listing_states(self) -> None:
        ready = self._nic("a", "0")
        pending = CHECK.replace(self._nic("b", "0", safe=False, reason="b has no readable IOMMU group"), host_unused=True)
        busy = self._nic("c", "1", safe=False, reason="bond0 has IPv4 addresses")
        rows = {r.name: r for r in CHECK.nic_listing_rows([ready, pending, busy])}
        self.assertEqual([rows[k].status for k in "abc"], ["OK", "WARN", "INFO"])
        self.assertIn("Host use: unused by the host and passthrough-ready", rows["a"].output)
        self.assertIn("unused by the host, not passthrough-ready yet: b has no readable IOMMU group", rows["b"].output)
        self.assertIn("Host use: in use by the host: bond0 has IPv4 addresses", rows["c"].output)
        self.assertEqual(CHECK.nic_listing_rows([])[0].status, "WARN")

    def test_list_pci_flag_lists_everything_and_skips_sizing(self) -> None:
        captured: list[tuple[str, list]] = []
        nic = self._nic("a", "0")
        amd = CHECK.PciTarget("0000:5e:00.0", ("1002", "740f"), "type-PCI", False, "x", "0", "gpu", "AMD")
        with patch.object(sys, "argv", ["x", "--list-pci"]), \
                patch.object(CHECK, "Console", return_value=object()), \
                patch.object(CHECK, "render_metadata"), \
                patch.object(CHECK, "render_section", side_effect=lambda c, title, rows: captured.append((title, list(rows)))), \
                patch.object(CHECK, "collect_nic_targets", return_value=[nic]), \
                patch.object(CHECK, "collect_all_gpus", return_value=[amd]), \
                patch.object(CHECK, "collect_cpu_topology", side_effect=AssertionError("sizing must not run")):
            self.assertEqual(CHECK.main(), 0)
        self.assertEqual([title for title, _ in captured], ["ALL NICs (lspci)", "ALL GPUs (lspci)", "GPU SUPPORT"])
        self.assertIn("Nvidia GPUs are supported with PCD in this release", captured[2][1][0].output)
        self.assertIn("this GPU is not", captured[1][1][0].output)

    def test_unsupported_gpu_row_has_message_devices_and_passed_bdfs_on_separate_lines(self) -> None:
        amd = CHECK.PciTarget("0000:86:00.0", ("1002", "740f"), "type-PCI", False, "x", "1", "gpu", "AMD Instinct")
        row = CHECK.unsupported_gpu_row([amd], ["0000:86:00.0"])
        self.assertEqual(row.status, "WARN")
        self.assertEqual(row.output.splitlines(), [
            "Only NVIDIA GPUs are supported with PCD in this release.",
            "  0000:86:00.0 AMD Instinct",
            "Passed on the command line and ignored: 0000:86:00.0",
        ])
        self.assertNotIn("\\n", row.output)
        self.assertEqual(len(CHECK.unsupported_gpu_row([amd], []).output.splitlines()), 2)

    def test_iommu_only_block_means_the_nic_itself_is_unused(self) -> None:
        self.assertTrue(CHECK.iommu_only_block("0000:17:00.0 has no readable IOMMU group"))
        self.assertTrue(CHECK.iommu_only_block("IOMMU group also contains: 0000:17:00.1"))
        self.assertFalse(CHECK.iommu_only_block("bond0 has IPv4 addresses"))
        self.assertFalse(CHECK.iommu_only_block("0000:17:00.0 currently has 4 enabled VFs"))
        self.assertFalse(CHECK.iommu_only_block("0000:17:00.0 is not present in sysfs"))

    def test_fresh_system_nic_without_iommu_group_is_unused_not_ready(self) -> None:
        inventory = (
            "0000:17:00.0 Ethernet controller [0200]: Example data NIC [8086:1593]\n"
            "0000:18:00.0 Ethernet controller [0200]: Example mgmt NIC [8086:1572]"
        )
        response = CHECK.CommandResult(("lspci",), 0, inventory, "")
        safety = {
            "0000:17:00.0": (False, "0000:17:00.0 has no readable IOMMU group"),
            "0000:18:00.0": (False, "bond0 has IPv4 addresses"),
        }
        with patch.object(CHECK, "run_command", return_value=response), \
                patch.object(CHECK, "pci_binding_safety", side_effect=lambda b: safety[b]), \
                patch.object(CHECK, "_pci_driver", return_value="ice"), \
                patch.object(CHECK, "_iommu_group_details", return_value=("unavailable", ())), \
                patch.object(CHECK, "detect_pci_device_type", return_value="type-PF"), \
                patch.object(CHECK, "read_pci_numa_node", return_value="0"), \
                patch.object(CHECK, "read_text", return_value=None):
            nics = {n.bdf: n for n in CHECK.collect_nic_targets()}
        data, mgmt = nics["0000:17:00.0"], nics["0000:18:00.0"]
        self.assertEqual((data.safe, data.unused), (False, True))
        self.assertIn("IOMMU not enabled yet?", data.reason)
        self.assertEqual((mgmt.safe, mgmt.unused), (False, False))

    def test_nic_section_lists_only_unused_nics_on_a_fresh_system(self) -> None:
        inventory = (
            "0000:17:00.0 Ethernet controller [0200]: Example unused NIC [8086:1593]\n"
            "0000:19:00.0 Ethernet controller [0200]: Example unused NIC [8086:1593]\n"
            "0000:18:00.0 Ethernet controller [0200]: Example host NIC [8086:1572]"
        )

        def command(args, timeout=CHECK.COMMAND_TIMEOUT):
            if args[:2] == ["lspci", "-Dnnk"]:
                return CHECK.CommandResult(tuple(args), 0, inventory, "")
            return CHECK.CommandResult(tuple(args), 127, "", "not installed")

        safety = {
            "0000:17:00.0": (True, "isolated"),
            "0000:19:00.0": (False, "0000:19:00.0 has no readable IOMMU group"),
            "0000:18:00.0": (False, "bond0 has IPv4 addresses"),
        }
        with patch.object(CHECK, "run_command", side_effect=command), \
                patch.object(CHECK, "pci_binding_safety", side_effect=lambda b: safety[b]), \
                patch.object(CHECK, "read_pci_numa_node", return_value="1"), \
                patch.object(CHECK, "read_text", return_value=None):
            rows = {r.name: r for r in CHECK.collect_pci_devices([])}
        self.assertIn("0000:17:00.0", rows)
        self.assertIn("0000:19:00.0", rows)
        self.assertNotIn("0000:18:00.0", rows)
        self.assertEqual(rows["0000:19:00.0"].status, "WARN")
        self.assertIn("Readiness: 0000:19:00.0 has no readable IOMMU group", rows["0000:19:00.0"].output)
        self.assertNotIn("Readiness:", rows["0000:17:00.0"].output)
        with patch.object(CHECK, "run_command", side_effect=command), \
                patch.object(CHECK, "pci_binding_safety", return_value=(False, "bond0 has IPv4 addresses")), \
                patch.object(CHECK, "read_text", return_value=None):
            empty = CHECK.collect_pci_devices([])
        self.assertIn("no NIC unused by the host was found", empty[0].output)

    def test_pending_nics_are_candidates_and_show_a_pending_line(self) -> None:
        gpu = self._gpu("g", "1")
        pending = CHECK.replace(
            self._nic("n", "1", safe=False, reason="n has no readable IOMMU group"), host_unused=True)
        busy = self._nic("m", "0", safe=False, reason="in use")
        rows = CHECK.numa_placement_recommendation([gpu], [pending, busy], self._plans())
        per_node = rows[0].output
        self.assertIn("      NIC pending: n   (unused, IOMMU not ready)\\n".replace("\\n", "\n"), per_node)
        self.assertIn("NIC in use:  m", per_node)
        option = next(r for r in rows if r.name.startswith("Option 1")).output
        self.assertIn("NIC n  node 1", option)
        self.assertIn("- n: n has no readable IOMMU group", option)
        self.assertEqual(CHECK.auto_select_nic_bdfs([pending, busy]), ["n"])

    def test_merge_targets_keeps_first_entry_per_bdf(self) -> None:
        a, b = self._nic("x", "0"), self._nic("x", "1")
        self.assertEqual(CHECK.merge_targets([a], [b, self._nic("y", "1")]), [a, self._nic("y", "1")])

    def test_recommended_node_without_pinned_capacity_says_to_rerun(self) -> None:
        text = self._text(CHECK.numa_placement_recommendation(
            [self._gpu("g", "0")], [self._nic("n", "0")], self._plans(dedicated_nodes=(1,)),
            single_vm_numa_node=1))
        self.assertIn("re-run with this flag", text)
        self.assertIn("this run is sized for node 1", text)


if __name__ == "__main__":
    unittest.main()
