from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT_PATH = Path(__file__).with_name("cpu_memory_nic_passthrough_check.py")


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
        self.assertEqual(sizing.sources[0], "requested host policy")
        forced = CHECK.derive_sizing(self.RECORDS, {0: 65536}, 3, None, None, None)
        self.assertEqual(forced.host_cores, 3)
        self.assertEqual(forced.sources[0], "CLI override")

    def test_detect_os_family(self) -> None:
        self.assertEqual(CHECK.detect_os_family('ID=ubuntu\nID_LIKE=debian'), "debian")
        self.assertEqual(CHECK.detect_os_family('ID="rocky"\nID_LIKE="rhel centos fedora"'), "rhel")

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
        self.assertIn("grub2-mkconfig -o /boot/grub2/grub.cfg --update-bls-cmdline", rhel)
        self.assertNotIn("grubby --update-kernel", rhel)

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
        self.assertIn("sed -i", step4.output)
        self.assertIn("--update-bls-cmdline", step4.output)
        self.assertNotIn("WANT=", step4.output)
        self.assertEqual(step4.status, "INFO")

    def test_step4_nothing_to_add(self) -> None:
        records = [CHECK.CpuRecord(c, 0, 0, c) for c in range(8)]
        plans = CHECK.calculate_plan(
            records, {0: 65536}, 1, 0, 8192, 0, {0: 32}
        )
        live = "intel_iommu=on iommu=pt default_hugepagesz=1G hugepagesz=1G hugepages=0:32 irqaffinity=0 transparent_hugepage=never"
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

    def test_step11_omits_unprescribed_kernel_tuning(self) -> None:
        text = self._guide_text("debian", CHECK.GpuPrestate(False, (), False))
        self.assertNotIn("isolcpus=", text)
        self.assertNotIn("nohz_full=", text)
        self.assertNotIn("rcu_nocbs=", text)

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
        self.assertEqual(names, ["intel_iommu", "iommu", "hugepages", "irqaffinity"])
        self.assertNotIn("isolcpus", names)
        self.assertNotIn("nohz_full", names)
        self.assertNotIn("rcu_nocbs", names)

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
        self.assertIn("left out of the stanza below: 0000:af:00.1", rows["10"].output)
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
        b = CHECK.PciTarget("0000:17:00.0", ("10de", "2204"), "type-PCI", True, "ok", "0")
        rows = self._multi_guide([a, b])
        self.assertIn(
            "pci_passthrough:alias=pci_8086_158a_pf:1,pci_10de_2204_pci:1",
            rows["11"].output,
        )
        self.assertIn("span host NUMA nodes 0, 1", rows["11"].output)

    def test_gpu_owned_slot_is_blocked_per_target(self) -> None:
        gpu = CHECK.GpuPrestate(True, ("0000:17:00.0",), True)
        a = CHECK.PciTarget("0000:17:00.0", ("10de", "2204"), "type-PCI", True, "ok", "0")
        rows = self._multi_guide([a], gpu)
        self.assertIn("already bound to vfio-pci for GPU passthrough", rows["9"].output)


if __name__ == "__main__":
    unittest.main()
