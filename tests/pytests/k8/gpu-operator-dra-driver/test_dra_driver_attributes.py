#!/usr/bin/python3

"""
Copyright (c) Advanced Micro Devices, Inc. All rights reserved.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

     http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""

"""
Test DRA driver device attributes.

This module combines two types of attribute tests:
1. Attribute structure/format validation (per DRA driver docs)
2. Attribute vs hardware validation (comparing with actual node data)

Based on: https://github.com/ROCm/k8s-gpu-dra-driver/blob/main/docs/driver-attributes.md
"""

import pytest
import time
import logging
import re
import lib.k8_util as k8_util
import lib.dra_util as dra_util
import lib.amdgpu as amdgpu_util
import lib.node_gpu_collector as node_collector
from lib.util import K8Helper

Logger = logging.getLogger("k8.test_dra_driver_attributes")


@pytest.fixture(autouse=True, scope="module")
def skip_module(environment):
    """Skip if not testing on K8s or if K8s version doesn't support DRA"""
    if environment.deployment_mode != "k8":
        pytest.skip(
            f"Skipping DRA driver attribute testcases for {environment.deployment_mode} deployment"
        )

    ret_code, version_info = k8_util.k8_get_version()
    if ret_code != 0:
        pytest.skip("Failed to get Kubernetes version")

    major_match = re.match(r"(\d+)", str(version_info.get("major", "0")))
    minor_match = re.match(r"(\d+)", str(version_info.get("minor", "0")))
    major = int(major_match.group(1)) if major_match else 0
    minor = int(minor_match.group(1)) if minor_match else 0

    if major < 1 or (major == 1 and minor < 32):
        pytest.skip(
            f"DRA requires Kubernetes 1.32+, but cluster is running {major}.{minor}"
        )

    dra_available, error_msg, _ = dra_util.check_dra_api_available()
    if not dra_available:
        pytest.skip(f"DRA API not available: {error_msg}")

    return


@pytest.fixture(scope="module")
def gpu_hardware_info(gpu_cluster, environment):
    """
    Collect hardware information for all GPU nodes once.

    This fixture collects hardware data only once per test module,
    reducing the number of pod creations from 3N to N (where N = number of nodes).

    Requires the amdgpu driver to be loaded before collecting hardware information.

    Returns:
        Dict mapping node_name -> {
            "hardware": {...},  # GPU hardware info from lspci + sysfs (includes partition data)
        }
    """
    Logger.info("=" * 70)
    Logger.info("Collecting hardware info for all GPU nodes (shared fixture)")
    Logger.info("=" * 70)

    gpu_nodes = [node for node in gpu_cluster.cluster_nodes if node.is_gpu_node()]
    K8Helper.triage(environment, len(gpu_nodes) > 0, "No AMD GPU nodes found in cluster")

    hardware_data = {}
    for node in gpu_nodes:
        node_name = node.host_name
        Logger.info(f"Collecting hardware info for node: {node_name}")

        # Collect all hardware info in one batch (includes partition data in sysfs)
        hw_info = node_collector.collect_gpu_hardware_info(gpu_cluster, node_name)

        hardware_data[node_name] = {
            "hardware": hw_info,
        }

        Logger.info(
            f"  ✓ {node_name}: {len(hw_info['gpus'])} GPUs with partition info"
        )

    Logger.info("=" * 70)
    Logger.info(f"✓ Hardware collection complete for {len(hardware_data)} node(s)")
    Logger.info("=" * 70)

    return hardware_data


def test_dra_driver_device_attributes(dra_driver_install, environment, gpu_cluster):
    """Test that DRA driver advertises all required device attributes.

    This test validates that the DRA driver correctly advertises all required
    device attributes for AMD GPUs via ResourceSlices. It checks both the
    presence and validity of each attribute.

    Validates:
        - ResourceSlices are created and populated (waits up to 60 seconds)
        - Each GPU device has all required attributes per upstream docs:
            * type: Device type ("amdgpu" or "amdgpu-partition")
            * deviceID: PCI device ID (e.g., "0x740f") - full GPUs only
            * productName: Product name (normalized)
            * driverVersion: Kernel driver version (semver)
            * numaNode: NUMA node the GPU is attached to
            * resource.kubernetes.io/pciBusID: PCI bus address (e.g., "0000:19:00.0")
            * resource.kubernetes.io/pcieRoot: PCIe root complex identifier
            * partitionProfile: Partition profile (optional, e.g., "spx_nps1")
        - Capacity attributes: memory, computeUnits, simdUnits
        - Attribute values are valid (correct types, reasonable ranges)
        - Partition attributes if device is partitioned

    Fixtures:
        dra_driver_install: Ensures DRA driver is installed and running

    kubectl equivalents:
        kubectl get resourceslices.resource.k8s.io
        kubectl get resourceslices -o yaml

    Expected outcome:
        All GPU devices have complete and valid attribute sets

    Reference:
        https://github.com/ROCm/k8s-gpu-dra-driver/blob/main/docs/driver-attributes.md
    """
    global Logger

    # Wait for ResourceSlices to be created and populated
    # DRA driver may take some time to discover and advertise devices
    Logger.info("Waiting for ResourceSlices to be populated...")
    max_wait = 60  # Wait up to 60 seconds
    amd_devices = []

    for attempt in range(6):  # 6 attempts x 10 seconds = 60 seconds
        time.sleep(10)

        resource_slices = dra_util.get_resource_slices()
        amd_devices = dra_util.get_amd_gpu_devices_from_slices(resource_slices)

        if len(amd_devices) > 0:
            Logger.info(
                f"Found {len(amd_devices)} AMD GPU device(s) in ResourceSlices after {(attempt + 1) * 10} seconds"
            )
            break

        Logger.debug(f"Attempt {attempt + 1}: No AMD devices found yet, waiting...")

    # Final check
    resource_slices = dra_util.get_resource_slices()
    K8Helper.triage(
        environment,
        len(resource_slices) > 0,
        "No ResourceSlices found in cluster - DRA driver may not be running correctly",
    )

    Logger.info(f"Found {len(resource_slices)} ResourceSlice(s) in cluster")

    # Extract AMD GPU devices
    amd_devices = dra_util.get_amd_gpu_devices_from_slices(resource_slices)

    # Provide more detailed error message if no devices found
    if len(amd_devices) == 0:
        # Check if we have GPU nodes with AMD hardware and driver loaded
        gpu_nodes = [node for node in gpu_cluster.cluster_nodes if node.is_gpu_node()]

        # Check if we have ResourceSlices with null devices (DRA driver bug)
        null_device_slices = [
            rs for rs in resource_slices
            if rs.get("spec", {}).get("driver") == "gpu.amd.com" and rs.get("spec", {}).get("devices") is None
        ]

        error_msg = "No AMD GPU devices found in ResourceSlices after waiting. "

        if len(gpu_nodes) == 0:
            error_msg += "\nNo GPU nodes found with AMD GPU hardware (lspci). "
            error_msg += "Check if: 1) AMD GPU hardware exists, 2) amdgpu driver is loaded"
        elif null_device_slices:
            # We have GPU nodes but ResourceSlices have null devices - DRA driver bug
            error_msg += f"\nFound {len(gpu_nodes)} GPU node(s) with AMD GPUs, but {len(null_device_slices)} ResourceSlice(s) have null devices. "
            error_msg += "This is likely a DRA driver bug for non-partitioned GPUs. "
            error_msg += f"\nGPU nodes: {[n.host_name for n in gpu_nodes]}"
            error_msg += f"\nAffected ResourceSlices: {[rs.get('metadata', {}).get('name') for rs in null_device_slices]}"
        else:
            error_msg += f"\nFound {len(gpu_nodes)} GPU node(s) but no ResourceSlices from DRA driver. "
            error_msg += "Check if: 1) DRA driver pods are running, 2) DRA driver has permissions to publish ResourceSlices"

        K8Helper.triage(environment, False, error_msg)

    Logger.info(f"Found {len(amd_devices)} AMD GPU device(s) in ResourceSlices")

    # Track device types
    full_gpu_count = 0
    partition_count = 0

    # Validate each device
    for device in amd_devices:
        device_type = device.get("type", "")

        if device_type == "amdgpu":
            full_gpu_count += 1
            dra_util.validate_full_gpu_attributes(device, environment)
        elif device_type == "amdgpu-partition":
            partition_count += 1
            dra_util.validate_partition_attributes(device, environment)
        else:
            Logger.warning(f"Unknown device type: {device_type}")

    Logger.info(f"Validated {full_gpu_count} full GPU(s)")
    Logger.info(f"Validated {partition_count} partition(s)")

    # At least one device should be validated
    K8Helper.triage(
        environment,
        (full_gpu_count + partition_count) > 0,
        "No valid AMD GPU devices found",
    )

    # Cross-device validations
    dra_util.validate_device_identifiers_uniqueness(amd_devices, environment)
    dra_util.validate_common_attributes_consistency(amd_devices, environment)
    dra_util.validate_partition_parent_correlation(amd_devices, environment)


def test_dra_gpu_count_matches_hardware(
    dra_driver_install, environment, gpu_hardware_info
):
    """Test that DRA advertises the same number of GPUs as detected by hardware.

    This test validates that the GPU count advertised by the DRA driver matches
    the actual number of GPUs detected on each node via hardware inspection
    (lspci and sysfs). This is a basic sanity check before detailed attribute
    validation.

    Validates:
        - DRA advertised GPU count matches hardware detected count
        - Count check performed per-node (all GPU nodes validated)
        - Only "amdgpu" type devices counted (partitions excluded)
        - Reports specific node if mismatch found

    Fixtures:
        dra_driver_install: Ensures DRA driver is installed
        gpu_hardware_info: Cached hardware info for all GPU nodes

    Hardware Detection Method:
        - Spawns privileged debug pod on each GPU node
        - Runs lspci to detect AMD GPUs
        - Reads /sys/class/drm to enumerate devices
        - Collects data once per test module (shared fixture)

    kubectl equivalents:
        kubectl get resourceslices -o yaml
        # Hardware detection uses privileged pod with lspci and sysfs

    Expected outcome:
        DRA count == Hardware count for all GPU nodes

    Notes:
        If this test fails but test_dra_devices_match_hardware passes,
        it may indicate a filtering or type classification issue.
    """
    global Logger

    # Check each GPU node using cached hardware info
    mismatches = []

    for node_name, hw_data in gpu_hardware_info.items():
        Logger.info(f"Validating node: {node_name}")

        # Use cached hardware info (collected once by fixture)
        hw_info = hw_data["hardware"]

        # Get DRA advertised devices for this node
        dra_devices = dra_util.get_amd_gpu_devices_from_slices(node_name=node_name)

        # Count hardware GPUs and partitions
        hw_gpu_count = len(hw_info["gpus"])
        hw_partition_count = sum(len(gpu.get("partitions", [])) for gpu in hw_info["gpus"])

        # Count DRA advertised devices by type
        dra_full_gpu_count = len([d for d in dra_devices if d.get("type") == "amdgpu"])
        dra_partition_count = len([d for d in dra_devices if d.get("type") == "amdgpu-partition"])

        Logger.info(f"  Hardware: {hw_gpu_count} GPU(s), {hw_partition_count} partition(s)")
        Logger.info(f"  DRA advertised: {dra_full_gpu_count} full GPU(s), {dra_partition_count} partition(s)")

        # Validation logic:
        # If no partitions detected in hardware, DRA should report full GPUs
        # If partitions detected, DRA reports all as partitions (including full GPU renderD)
        if hw_partition_count == 0:
            # Unpartitioned GPUs - expect full GPU type
            if hw_gpu_count != dra_full_gpu_count:
                mismatches.append(
                    f"{node_name}: Unpartitioned GPUs - HW={hw_gpu_count}, DRA full GPUs={dra_full_gpu_count}"
                )
        else:
            # Partitioned GPUs - expect partition type for all devices
            if hw_partition_count != dra_partition_count:
                mismatches.append(
                    f"{node_name}: Partitioned GPUs - HW partitions={hw_partition_count}, DRA partitions={dra_partition_count}"
                )

    # Report results
    if mismatches:
        error_msg = f"GPU/partition count mismatches found:\n" + "\n".join(mismatches)
        Logger.error(error_msg)
        K8Helper.triage(environment, False, error_msg)
    else:
        Logger.info("✓ All nodes: DRA device count matches hardware detection")


def test_dra_devices_match_hardware(dra_driver_install, environment, gpu_hardware_info):
    """Test that DRA advertised GPU attributes match hardware per PCI address.

    This is the most comprehensive validation test. It performs deep attribute
    comparison for each GPU individually, using PCI address as the correlation
    key. This provides precise debugging - identifies exactly which GPU and
    which attribute has mismatched data.

    Validates (per GPU, correlated by resource.kubernetes.io/pciBusID):
        - pciBusID: DRA matches hardware PCI address (normalized to long format)
        - deviceID: DRA matches hardware PCI device ID
        - productName: DRA matches hardware product name
        - driverVersion: DRA matches hardware driver version
        - Partition attributes (if GPU is partitioned):
            * partitionProfile: Matches compute_memory partition format

    Fixtures:
        dra_driver_install: Ensures DRA driver is installed
        gpu_hardware_info: Cached hardware info for all GPU nodes

    Hardware Detection Method:
        - Reads /sys/class/drm/card*/device/* for GPU attributes
        - Uses lspci for PCI address validation
        - Collects partition info from sysfs
        - Data collected once per module (shared fixture)

    Correlation Method:
        1. Build hardware GPU map by PCI address (normalized)
        2. For each DRA device, find matching hardware GPU by PCI
        3. Compare all attributes individually
        4. Report any mismatches with details

    kubectl equivalents:
        kubectl get resourceslices -o yaml
        # Hardware: privileged pod reading /sys/class/drm and lspci

    Expected outcome:
        All DRA GPU attributes match corresponding hardware values

    Error Reporting:
        - Lists all mismatches with node, PCI address, attribute name
        - Shows expected (hardware) vs actual (DRA) values
        - Reports missing GPUs (in hardware but not in DRA or vice versa)

    Notes:
        This test is most useful for debugging attribute issues. If it fails,
        check the detailed mismatch report to identify the specific problem.
    """
    global Logger

    all_mismatches = []

    for node_name, hw_data in gpu_hardware_info.items():
        Logger.info(f"Validating GPU attributes for node: {node_name}")

        # Use cached hardware info (collected once by fixture)
        hw_info = hw_data["hardware"]

        # Build hardware GPU map by PCI address (use full format from collector)
        hw_gpus_by_pci = {}
        for gpu in hw_info["gpus"]:
            # Prefer pci_address_full (always set by enhanced collector)
            # Fallback to pci_address with normalization for backward compatibility
            pci_addr = gpu.get("pci_address_full")
            if not pci_addr:
                pci_addr = gpu.get("pci_address", "")
                # Normalize short format to long format (0000:06:00.0)
                if pci_addr and pci_addr.count(":") == 1:
                    pci_addr = f"0000:{pci_addr}"

            if pci_addr:
                hw_gpus_by_pci[pci_addr] = gpu

        Logger.info(f"  Hardware GPUs by PCI: {list(hw_gpus_by_pci.keys())}")

        # Get DRA devices for this node
        dra_devices = dra_util.get_amd_gpu_devices_from_slices(node_name=node_name)

        # Build DRA device map by PCI address (can have full GPU + partitions on same PCI)
        # Per upstream docs, attribute is "resource.kubernetes.io/pciBusID"
        dra_devices_by_pci = {}
        for device in dra_devices:
            pci_addr = device["attributes"].get("resource.kubernetes.io/pciBusID", "")
            if pci_addr:
                if pci_addr not in dra_devices_by_pci:
                    dra_devices_by_pci[pci_addr] = []
                dra_devices_by_pci[pci_addr].append(device)

        # Pick representative device per PCI for common attribute checks
        # Prefer full GPU (type: amdgpu), otherwise the partition with lowest renderIndex
        # (which represents the full GPU view in partitioned mode)
        dra_primary_by_pci = {}
        for pci_addr, devices in dra_devices_by_pci.items():
            full_gpu = next((d for d in devices if d.get("type") == "amdgpu"), None)
            if full_gpu:
                dra_primary_by_pci[pci_addr] = full_gpu
            else:
                # For partitioned GPUs, pick the one with lowest renderIndex
                # This matches the hardware GPU's cardIndex/renderIndex
                sorted_devices = sorted(
                    devices,
                    key=lambda d: d.get("attributes", {}).get("renderIndex", 999)
                )
                dra_primary_by_pci[pci_addr] = sorted_devices[0] if sorted_devices else devices[0]

        Logger.info(f"  DRA devices by PCI: {list(dra_devices_by_pci.keys())}")

        # Check for missing GPUs
        hw_pci_addrs = set(hw_gpus_by_pci.keys())
        dra_pci_addrs = set(dra_devices_by_pci.keys())

        missing_in_dra = hw_pci_addrs - dra_pci_addrs
        extra_in_dra = dra_pci_addrs - hw_pci_addrs

        if missing_in_dra:
            error_msg = f"Node {node_name}: GPUs in hardware but not advertised in DRA: {missing_in_dra}"
            Logger.error(error_msg)
            all_mismatches.append(error_msg)

        if extra_in_dra:
            error_msg = f"Node {node_name}: GPUs advertised in DRA but not found in hardware: {extra_in_dra}"
            Logger.error(error_msg)
            all_mismatches.append(error_msg)

        # Compare each matched GPU's attributes
        for pci_addr in hw_pci_addrs & dra_pci_addrs:
            hw_gpu = hw_gpus_by_pci[pci_addr]
            dra_devices_for_pci = dra_devices_by_pci[pci_addr]
            dra_gpu = dra_primary_by_pci[pci_addr]

            Logger.debug(f"  Comparing GPU at {pci_addr}")

            # Validate partition profile and type from hardware partition state
            dra_util.validate_partition_profile_from_hardware(
                node_name, pci_addr, hw_gpu, dra_devices_for_pci, environment
            )

            # If hardware shows partitions, validate DRA reports correct partition count
            hw_partitions = hw_gpu.get("partitions", [])
            if hw_partitions:
                hw_partition_count = len(hw_partitions)
                dra_partition_count = len([d for d in dra_devices_for_pci if d.get("type") == "amdgpu-partition"])

                K8Helper.triage(
                    environment,
                    hw_partition_count == dra_partition_count,
                    f"Node {node_name}, PCI {pci_addr}: Hardware has {hw_partition_count} partition(s), "
                    f"but DRA advertises {dra_partition_count} partition(s)",
                )
                Logger.info(f"  ✓ Partition count matches: {dra_partition_count} partition(s)")

            # Compare GPU attributes between hardware and DRA
            error_msg = dra_util.validate_device_id_match(node_name, pci_addr, hw_gpu, dra_gpu)
            if error_msg:
                all_mismatches.append(error_msg)

            error_msg = dra_util.validate_product_name_match(node_name, pci_addr, hw_gpu, dra_gpu)
            if error_msg:
                all_mismatches.append(error_msg)

            error_msg = dra_util.validate_driver_version_match(
                node_name, pci_addr, hw_gpu, dra_gpu
            )
            if error_msg:
                all_mismatches.append(error_msg)

        if not missing_in_dra and not all_mismatches:
            Logger.info(f"  ✓ All {len(hw_pci_addrs)} GPUs validated successfully")

    # Final triage
    K8Helper.triage(
        environment,
        len(all_mismatches) == 0,
        (
            f"GPU attribute mismatches found: {all_mismatches}"
            if all_mismatches
            else ""
        ),
    )

    Logger.info(
        f"✓ All nodes: DRA GPU attributes match hardware (validated {sum(len(hw_data['hardware']['gpus']) for hw_data in gpu_hardware_info.values())} total GPUs)"

    )


@pytest.mark.level1
def test_dra_partition_profile_requires_driver_binding(
    dra_driver_install, environment, gpu_hardware_info
):
    """Test that partitionProfile is only advertised for GPUs bound to the amdgpu driver.

    Background:
        The DRA driver discovers GPUs and publishes their attributes in
        ResourceSlice objects. One of those attributes is partitionProfile,
        which reports the current GPU partitioning mode (e.g., "spx_nps1",
        "dpx_nps2"). This value is read from sysfs:

            /sys/module/amdgpu/drivers/pci:amdgpu/<pci_addr>/current_compute_partition
            /sys/module/amdgpu/drivers/pci:amdgpu/<pci_addr>/current_memory_partition

        Only GPUs bound to the amdgpu kernel driver appear under that path.
        GPUs that are not bound (e.g., assigned to vfio-pci for passthrough,
        or the driver is blacklisted/not loaded) will NOT have entries there.

    Bug being validated:
        Today the DRA driver advertises a partitionProfile attribute regardless
        of whether the GPU is actually under /sys/module/amdgpu/drivers/pci:amdgpu/.
        When the driver is not bound, the profile value is stale or defaulted,
        which can mislead schedulers and users.

    Expected DRA driver behavior:
        - GPU bound to amdgpu (PCI addr exists under sysfs driver path):
            partitionProfile = "<compute>_<memory>" from sysfs (e.g., "dpx_nps2")
        - GPU NOT bound to amdgpu (PCI addr absent from sysfs driver path):
            partitionProfile = "" (empty string, or attribute omitted entirely)

    How the test works:
        1. The gpu_hardware_info fixture collects GPU data from two sources:
           - lspci: finds ALL AMD GPUs by PCI vendor ID 1002 (any driver)
           - sysfs: reads /sys/module/amdgpu/drivers/pci:amdgpu/ (only bound GPUs)
        2. GPUs that appear in lspci but have no sysfs partition fields
           (current_compute_partition is None) are classified as "driver-unbound".
        3. For each GPU, the test reads the partitionProfile attribute from the
           DRA ResourceSlice (kubectl get resourceslices -o yaml).
        4. Driver-bound GPUs: partitionProfile must match hardware sysfs state.
        5. Driver-unbound GPUs: partitionProfile must be empty.

    DRA driver fix guidance:
        In the GPU discovery/enumeration code, before setting partitionProfile:
            1. Check if the GPU's PCI address exists under
               /sys/module/amdgpu/drivers/pci:amdgpu/
            2. If not present, set partitionProfile to "" (or omit the attribute)
            3. Only read current_compute_partition / current_memory_partition
               when the GPU is confirmed under that path

    Fixtures:
        dra_driver_install: Ensures DRA driver DaemonSet is deployed and running.
        gpu_hardware_info: Cached per-node hardware info from lspci + sysfs.
            Only GPUs bound to amdgpu will have sysfs partition fields populated.
    """
    global Logger

    errors = []

    for node_name, hw_data in gpu_hardware_info.items():
        Logger.info(f"Checking partitionProfile driver binding for node: {node_name}")

        hw_info = hw_data["hardware"]

        # Build sets of PCI addresses with and without sysfs data.
        # sysfs data (current_compute_partition etc.) only exists for GPUs
        # under /sys/module/amdgpu/drivers/pci:amdgpu/
        driver_bound_pci = set()
        driver_unbound_pci = set()

        for gpu in hw_info["gpus"]:
            pci_addr = gpu.get("pci_address_full")
            if not pci_addr:
                pci_addr = gpu.get("pci_address", "")
                if pci_addr and pci_addr.count(":") == 1:
                    pci_addr = f"0000:{pci_addr}"

            if not pci_addr:
                continue

            has_sysfs = bool(
                gpu.get("current_compute_partition") is not None
                or gpu.get("current_memory_partition") is not None
            )
            if has_sysfs:
                driver_bound_pci.add(pci_addr)
            else:
                driver_unbound_pci.add(pci_addr)

        Logger.info(f"  Driver-bound GPUs: {sorted(driver_bound_pci)}")
        Logger.info(f"  Driver-unbound GPUs: {sorted(driver_unbound_pci)}")

        # Get DRA devices grouped by PCI address
        dra_devices = dra_util.get_amd_gpu_devices_from_slices(node_name=node_name)
        dra_devices_by_pci = {}
        for device in dra_devices:
            pci = device["attributes"].get("resource.kubernetes.io/pciBusID", "")
            if pci:
                dra_devices_by_pci.setdefault(pci, []).append(device)

        # Check driver-bound GPUs: partitionProfile should be valid
        for pci_addr in driver_bound_pci:
            if pci_addr not in dra_devices_by_pci:
                continue

            hw_gpu = next(
                (g for g in hw_info["gpus"]
                 if g.get("pci_address_full", f"0000:{g.get('pci_address', '')}") == pci_addr),
                None,
            )
            if not hw_gpu:
                continue

            hw_compute = (hw_gpu.get("current_compute_partition") or "").strip().upper()
            hw_memory = (hw_gpu.get("current_memory_partition") or "").strip().upper()

            if hw_compute and hw_memory:
                expected = f"{hw_compute.lower()}_{hw_memory.lower()}"
                for d in dra_devices_by_pci[pci_addr]:
                    profile = (d.get("attributes", {}).get("partitionProfile") or "").strip().lower()
                    if profile and profile != expected:
                        msg = (
                            f"Node {node_name}, PCI {pci_addr}: "
                            f"partitionProfile='{profile}' != expected '{expected}' from hardware"
                        )
                        Logger.error(msg)
                        errors.append(msg)

                Logger.info(f"  ✓ {pci_addr}: partitionProfile matches hardware ({expected})")

        # Check driver-unbound GPUs: partitionProfile must be empty
        for pci_addr in driver_unbound_pci:
            if pci_addr not in dra_devices_by_pci:
                continue

            for d in dra_devices_by_pci[pci_addr]:
                profile = (d.get("attributes", {}).get("partitionProfile") or "").strip()
                if profile:
                    msg = (
                        f"Node {node_name}, PCI {pci_addr}: GPU not under "
                        f"/sys/module/amdgpu/drivers/pci:amdgpu/ but DRA advertises "
                        f"partitionProfile='{profile}' (should be empty)"
                    )
                    Logger.error(msg)
                    errors.append(msg)

            Logger.info(f"  ✓ {pci_addr}: partitionProfile correctly empty (driver not bound)")

        # Also check for DRA devices with PCI addresses not in hardware at all
        unknown_pci = set(dra_devices_by_pci.keys()) - driver_bound_pci - driver_unbound_pci
        for pci_addr in unknown_pci:
            for d in dra_devices_by_pci[pci_addr]:
                profile = (d.get("attributes", {}).get("partitionProfile") or "").strip()
                if profile:
                    msg = (
                        f"Node {node_name}, PCI {pci_addr}: DRA device not found in "
                        f"hardware scan but advertises partitionProfile='{profile}'"
                    )
                    Logger.error(msg)
                    errors.append(msg)

    K8Helper.triage(
        environment,
        len(errors) == 0,
        f"partitionProfile driver-binding violations: {errors}" if errors else "",
    )

    Logger.info(
        "✓ All nodes: partitionProfile correctly reflects driver binding state"
    )
