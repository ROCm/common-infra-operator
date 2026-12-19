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
import lib.common as common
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


def test_dra_driver_device_attributes(dra_driver_install, environment, gpu_cluster, images):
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

    # Each device shape has its own required attributes
    validators = {
        dra_util.DEVICE_SHAPE_FULL_GPU: dra_util.validate_full_gpu_attributes,
        dra_util.DEVICE_SHAPE_DCM_PARTITION: dra_util.validate_dcm_partition_attributes,
        dra_util.DEVICE_SHAPE_AUTO_PARTITION: dra_util.validate_auto_partition_attributes,
    }
    shape_counts = {shape: 0 for shape in validators}
    series_by_node = {node.host_name: node.gpu_series for node in gpu_cluster.cluster_nodes}
    dra_driver_version = dra_util.get_dra_driver_version(images)

    # Validate each device
    for device in amd_devices:
        device_type = device.get("type", "")

        if device_type not in ("amdgpu", "amdgpu-partition"):
            Logger.warning(f"Unknown device type: {device_type}")
            continue

        shape = dra_util.classify_device(device)
        shape_counts[shape] += 1
        validators[shape](
            device,
            environment,
            series_by_node.get(device.get("node_name")),
            dra_driver_version,
        )

    for shape, count in shape_counts.items():
        Logger.info(f"Validated {count} device(s) of shape '{shape}'")

    # At least one device should be validated
    K8Helper.triage(
        environment,
        sum(shape_counts.values()) > 0,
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
        - With AutoPartition off, only "amdgpu" type devices counted (partitions excluded)
        - With AutoPartition on, compares the distinct physical GPUs the advertised
          devices belong to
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

        auto_partition_devices = [
            device
            for device in dra_devices
            if dra_util.classify_device(device) == dra_util.DEVICE_SHAPE_AUTO_PARTITION
        ]

        if auto_partition_devices:
            # One device is advertised per layout a GPU could take, so the devices are
            # counted back to the physical GPUs they belong to
            advertised_gpus = {
                dra_util.get_device_pci_address(device) for device in dra_devices
            }
            advertised_gpus.discard("")

            Logger.info(
                f"  AutoPartition is on: {len(dra_devices)} advertised device(s) across "
                f"{len(advertised_gpus)} physical GPU(s)"
            )

            if hw_gpu_count != len(advertised_gpus):
                mismatches.append(
                    f"{node_name}: AutoPartition on - HW={hw_gpu_count} GPU(s), devices "
                    f"advertised across {len(advertised_gpus)} physical GPU(s)"
                )
            continue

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


def test_dra_devices_match_hardware(dra_driver_install, environment, gpu_hardware_info, images):
    """Test that DRA advertised GPU attributes match hardware per PCI address.

    This is the most comprehensive validation test. It performs deep attribute
    comparison for each GPU individually, using PCI address as the correlation
    key. This provides precise debugging - identifies exactly which GPU and
    which attribute has mismatched data.

    Validates (per GPU, correlated by PCI address):
        - pciBusID: DRA matches hardware PCI address (normalized to long format)
        - deviceID: DRA matches hardware PCI device ID
        - productName: DRA matches hardware product name
        - driverVersion: DRA matches hardware driver version
        - driverVersionFull: DRA matches the node's full amdgpu version
        - numaNode and resource.kubernetes.io/numaNode: both match the node's numa_node
        - memory capacity (whole GPUs only): matches the node's VRAM size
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
    dra_driver_version = dra_util.get_dra_driver_version(images)
    # The list form needs the gate in kube-apiserver and kube-scheduler, which a test cannot
    # set. When it is on the driver's gate decides which form is published, so both are valid
    list_form_allowed, _, _ = dra_util.check_feature_gate_enabled(
        ["kube-apiserver", "kube-scheduler"], "DRAListTypeAttributes"
    )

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
        dra_devices_by_pci = {}
        for device in dra_devices:
            pci_addr = dra_util.get_device_pci_address(device)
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

            for device in dra_devices_for_pci:
                whole_gpu = (
                    dra_util.classify_device(device)
                    == dra_util.DEVICE_SHAPE_FULL_GPU
                )
                # A partition has its own NUMA node and its own share of the VRAM,
                # so only a whole GPU is compared against the GPU's hardware values
                dra_util.validate_numa_attributes(
                    device["name"],
                    device["attributes"],
                    hw_gpu.get("numa_node"),
                    environment,
                    compare_value=whole_gpu,
                    dra_driver_version=dra_driver_version,
                    list_form_allowed=list_form_allowed,
                )
                dra_util.validate_driver_version_attributes(
                    device["name"],
                    device["attributes"],
                    hw_gpu.get("driverVersion"),
                    environment,
                    dra_driver_version,
                )
                if whole_gpu:
                    dra_util.validate_memory_matches_vram(
                        device["name"],
                        device["capacity"],
                        hw_gpu.get("mem_info_vram_total"),
                        environment,
                    )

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
            pci = dra_util.get_device_pci_address(device)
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


def test_dra_device_publish_order_survives_restart(
    dra_driver_install,
    dra_driver_namespace,
    dra_driver_release_name,
    gpu_cluster,
    environment,
    request,
):
    """Test that devices keep their published order across plugin restarts.

    Devices are published sorted by name. The scheduler walks the published list in
    order and the driver republishes it on every restart, so an order that shifted
    while the scheduler held an earlier copy could misallocate. The restarts run with
    claims held live, which is where the driver rebuilds its checkpointed state.

    Validates:
        - The first read is already sorted by name
        - Every read after a restart matches the first, in order
        - Running Pods are undisturbed: same devices, claims allocated and reserved

    Fixtures:
        dra_driver_install: Ensures DRA driver is installed and running
        dra_driver_release_name: Helm release name, used to find the plugin DaemonSet
        gpu_cluster: Testbed node list, the source of which nodes carry GPUs

    kubectl equivalents:
        kubectl get resourceslices -o yaml
        kubectl delete pod <kubelet-plugin-pod> -n <namespace>
        kubectl get resourceclaim <name> -n <namespace> -o yaml

    Expected outcome:
        Publish order is identical across restarts while allocations are held
    """
    global Logger

    daemonset_name = f"{dra_driver_release_name}-k8s-gpu-dra-driver-kubeletplugin"

    # From the testbed, not the feature labels: no node labeller runs with an inbox driver
    gpu_host_names = {
        node.host_name for node in gpu_cluster.cluster_nodes if node.is_gpu_node()
    }
    ret_code, cluster_nodes = k8_util.k8_get_nodes()
    K8Helper.triage(
        environment, ret_code == 0 and bool(cluster_nodes), "Failed to read cluster nodes"
    )
    gpu_nodes = [
        node
        for node in cluster_nodes
        if node["metadata"]["name"] in gpu_host_names
        and any(
            condition.get("type") == "Ready" and condition.get("status") == "True"
            for condition in node.get("status", {}).get("conditions", [])
        )
    ]
    K8Helper.triage(
        environment,
        bool(gpu_nodes),
        f"None of the testbed's GPU nodes {sorted(gpu_host_names)} are in the cluster "
        f"and Ready",
    )

    def published_names(node_name):
        return [
            device.get("name")
            for device in dra_util.get_amd_gpu_devices_from_slices(node_name=node_name)
        ]

    target_node, target_hostname, first_read = None, None, []
    for node in gpu_nodes:
        names = published_names(node["metadata"]["name"])
        if len(names) >= 2:
            target_node = node["metadata"]["name"]
            target_hostname = k8_util.k8_get_node_hostname(node)
            first_read = names
            break

    if not target_node:
        pytest.skip("No node advertises two devices")

    Logger.info(f"Node {target_node} publishes {first_read}")
    K8Helper.triage(
        environment,
        first_read == sorted(first_read),
        f"Node {target_node} publishes {first_read}, expected sorted by name",
    )

    claim_names = ["publish-order-claim-a", "publish-order-claim-b"]
    pod_names = ["publish-order-pod-a", "publish-order-pod-b"]
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(
        dra_driver_namespace, pod_names=pod_names, claim_names=claim_names
    )
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            dra_driver_namespace, pod_names=pod_names, claim_names=claim_names
        )
    )

    for claim_name, pod_name in zip(claim_names, pod_names):
        ret_code, _, ret_stderr = dra_util.create_resource_claim(
            claim_name, dra_driver_namespace, dra_util.DEVICE_CLASS_NAME
        )
        K8Helper.triage(
            environment, ret_code == 0, f"Failed to create {claim_name}: {ret_stderr}"
        )
        ret_code, _, ret_stderr = dra_util.create_pod_with_resource_claim(
            pod_name,
            dra_driver_namespace,
            claim_name,
            image=dra_util.TEST_POD_IMAGE,
            node_selector={"kubernetes.io/hostname": target_hostname},
        )
        K8Helper.triage(
            environment, ret_code == 0, f"Failed to create {pod_name}: {ret_stderr}"
        )

    pod_infos = [common.PodInfo(name, 1, 1) for name in pod_names]
    failed_pods = k8_util.k8_check_pod_running(dra_driver_namespace, pod_infos)
    K8Helper.triage(
        environment,
        not failed_pods,
        f"Pods did not reach Running on {target_node} - {failed_pods}",
    )

    held_devices = {
        claim_name: dra_util.get_allocated_devices(
            dra_util.get_resource_claim(claim_name, dra_driver_namespace)
        )
        for claim_name in claim_names
    }
    for claim_name, devices in held_devices.items():
        K8Helper.triage(
            environment,
            len(devices) == 1,
            f"{claim_name} holds {sorted(devices)}, expected one device",
        )
    Logger.info(f"Live allocations on {target_node}: {held_devices}")

    def check_claims_still_held(restart):
        for claim_name in claim_names:
            claim = dra_util.get_resource_claim(claim_name, dra_driver_namespace) or {}
            allocated = dra_util.get_allocated_devices(claim)
            K8Helper.triage(
                environment,
                allocated == held_devices[claim_name],
                f"Restart {restart}: {claim_name} holds {sorted(allocated)}, "
                f"expected {sorted(held_devices[claim_name])}",
            )
            K8Helper.triage(
                environment,
                bool(claim.get("status", {}).get("reservedFor")),
                f"Restart {restart}: {claim_name} is no longer reserved for a Pod",
            )

    def plugin_pod_on_node():
        live = dra_util.get_live_dra_driver_pods(
            dra_driver_namespace, pod_name_pattern=daemonset_name, node_name=target_node
        )
        return live[0] if live else None

    for restart in (1, 2):
        old_pod = plugin_pod_on_node()
        K8Helper.triage(
            environment,
            old_pod is not None,
            f"Failed to get the kubelet-plugin Pod on {target_node}",
        )
        old_uid = old_pod["metadata"]["uid"]
        old_name = old_pod["metadata"]["name"]

        Logger.info(f"Restart {restart}: deleting {old_name} on {target_node}")
        ret_code, _, ret_stderr = k8_util.k8_delete_pod(old_name, dra_driver_namespace)
        K8Helper.triage(
            environment, ret_code == 0, f"Failed to delete {old_name}: {ret_stderr}"
        )

        def plugin_replaced(deleted_uid=old_uid):
            pod = plugin_pod_on_node()
            if pod is None:
                return False, "no kubelet-plugin Pod on the node yet"
            if pod["metadata"]["uid"] == deleted_uid:
                return False, f"{pod['metadata']['name']} is still the deleted Pod"
            statuses = pod.get("status", {}).get("container_statuses") or []
            ready = bool(statuses) and all(status.get("ready") for status in statuses)
            return ready, f"{pod['metadata']['name']} ready={ready}"

        replaced, detail = dra_util.wait_until(
            plugin_replaced, f"kubelet-plugin Pod replaced on {target_node}"
        )
        K8Helper.triage(
            environment,
            replaced,
            f"Restart {restart}: the kubelet-plugin Pod on {target_node} was not "
            f"replaced and ready - {detail}",
        )

        republished, detail = dra_util.wait_for_dra_driver_rollout(
            daemonset_name, dra_driver_namespace, [target_node]
        )
        K8Helper.triage(
            environment,
            republished,
            f"Restart {restart}: DRA driver rollout or device publishing incomplete "
            f"on {target_node}: {detail}",
        )

        after_restart = published_names(target_node)
        K8Helper.triage(
            environment,
            after_restart == first_read,
            f"Restart {restart}: node {target_node} publishes {after_restart}, "
            f"expected {first_read}",
        )

        failed_pods = k8_util.k8_check_pod_running(dra_driver_namespace, pod_infos)
        K8Helper.triage(
            environment,
            not failed_pods,
            f"Restart {restart}: Pods no longer Running - {failed_pods}",
        )
        check_claims_still_held(restart)

    Logger.info(
        f"✓ {target_node} kept its publish order across two restarts with claims held"
    )


def test_dra_numa_aligned_claim_shares_numa_node(
    dra_driver_install, dra_driver_namespace, gpu_cluster, environment, request
):
    """Test that a claim constrained to one NUMA node still allocates and keeps its devices together.

    The documented NUMA-aligned pattern ties a claim's devices together with
    matchAttribute on gpu.amd.com/numaNode. The driver also publishes the standard
    resource.kubernetes.io/numaNode, and claims written before it must keep working.

    Validates:
        - A claim for two GPUs constrained by matchAttribute gpu.amd.com/numaNode is
          allocated and its Pod runs
        - The two devices it was given are on the same NUMA node

    Fixtures:
        dra_driver_install: Ensures DRA driver is installed and running
        dra_driver_namespace: Namespace the claim and Pod are created in
        gpu_cluster: Testbed node list, the source of which nodes carry GPUs

    kubectl equivalents:
        kubectl get resourceslices -o yaml
        kubectl get resourceclaim <name> -n <namespace> -o yaml

    Expected outcome:
        The constrained claim is allocated with both devices on one NUMA node
    """
    global Logger

    namespace = dra_driver_namespace

    target_node = None
    for node_name in sorted(node.host_name for node in gpu_cluster.cluster_nodes if node.is_gpu_node()):
        gpus_by_numa = {}
        for device in dra_util.get_amd_gpu_devices_from_slices(node_name=node_name):
            numa = device["attributes"].get("numaNode")
            if (
                dra_util.classify_device(device) == dra_util.DEVICE_SHAPE_FULL_GPU
                and isinstance(numa, int)
                and numa >= 0
            ):
                gpus_by_numa.setdefault(numa, []).append(device["name"])
        if any(len(names) >= 2 for names in gpus_by_numa.values()):
            target_node = node_name
            break
    if target_node is None:
        pytest.skip("No node has two whole GPUs on one NUMA node")

    claim_name, pod_name = "numa-aligned-claim", "numa-aligned-pod"
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(namespace, pod_names=[pod_name], claim_names=[claim_name])
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace, pod_names=[pod_name], claim_names=[claim_name]
        )
    )

    ret_code, _, ret_stderr = dra_util.create_resource_claim(
        claim_name, namespace, dra_util.DEVICE_CLASS_NAME, device_count=2,
        match_attribute=f"{dra_util.DRIVER_NAME}/numaNode",
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to create {claim_name}: {ret_stderr}"
    )
    ret_code, _, ret_stderr = dra_util.create_pod_with_resource_claim(
        pod_name, namespace, claim_name, image=dra_util.TEST_POD_IMAGE,
        node_selector={"kubernetes.io/hostname": target_node},
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to create {pod_name}: {ret_stderr}"
    )
    failed_pods = k8_util.k8_check_pod_running(namespace, [common.PodInfo(pod_name, 1, 1)])
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{pod_name} with a claim for two GPUs on one NUMA node did not reach Running "
        f"on {target_node}, which has two such GPUs - {failed_pods}",
    )

    given = dra_util.get_allocated_devices(dra_util.get_resource_claim(claim_name, namespace))
    published = {
        device["name"]: device
        for device in dra_util.get_amd_gpu_devices_from_slices(node_name=target_node)
    }
    numa_nodes = {published[name]["attributes"].get("numaNode") for name in given if name in published}
    K8Helper.triage(
        environment,
        len(given) == 2 and given <= set(published) and len(numa_nodes) == 1 and None not in numa_nodes,
        f"{claim_name} was given {sorted(given)} on NUMA node(s) {sorted(numa_nodes, key=str)}, "
        f"expected two devices on one NUMA node",
    )
    Logger.info(f"✓ {claim_name} was given {sorted(given)}, both on NUMA node {numa_nodes.pop()}")
