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
Helpers shared by the AutoPartition tests of the operator and Helm suites.

The two suites differ in how the gate is turned on; reading what the driver publishes,
claiming a layout and checking the outcome is the same, and lives here. The body of a test
that is the same in both lives here as a check_* function: each suite keeps its own thin
test, which supplies its fixtures, its namespace and anything that differs, such as how the
gate is set.
"""

import json
import logging
import re
import pytest
import lib.amdgpu as amdgpu_util
import lib.cluster_util as cluster_util
import lib.common as common
import lib.dra_util as dra_util
import lib.k8_util as k8_util
import lib.node_gpu_collector as node_collector
from lib.util import K8Helper

Logger = logging.getLogger("lib.dra_autopartition_util")

# The extended resource name the DRA driver maps onto its whole-GPU DeviceClass by default
DEFAULT_EXTENDED_RESOURCE = "amd.com/gpu"
# Capacities are not an accuracy check: a per-partition share is an estimate that can be a few
# MiB off, and a count is rounded, so a deviation this small, or of one unit, is not a fault
CAPACITY_TOLERANCE = 0.01


def claimable_profiles(series):
    """Layouts a model supports, in the model's order

    Args:
        series: GPU series, such as MI300X

    Returns:
        list: Upper-case layout names
    """
    return [
        profile.upper()
        for profile in amdgpu_util.get_gpu_features_by_series(series).get("partition_profiles", [])
    ]


def parametrize_repartition_layouts(metafunc):
    """Parametrize the repartition test with the layouts this model supports.

    The first cpx, dpx and qpx layout, and the first nps2 layout where there is one, so
    every compute mode and every memory mode the other cases do not apply is reached. Not
    every supported profile: each case repartitions real hardware and resets it afterwards.
    """
    if "layout" not in metafunc.fixturenames:
        return

    try:
        all_series, _ = cluster_util.detect_cluster_gpu_info(metafunc.config)
    except Exception as e:
        Logger.warning(f"GPU series unreadable at collection: {e}")
        all_series = []

    supported = []
    for series in all_series or []:
        for profile in claimable_profiles(series):
            if profile not in supported:
                supported.append(profile)

    chosen = [
        match
        for compute in ("CPX", "DPX", "QPX")
        for match in [next((p for p in supported if p.startswith(compute)), None)]
        if match
    ]
    # nps4 is applied by the memory-mode cases; nps2 is applied nowhere else
    nps2 = next((p for p in supported if p.endswith("_NPS2")), None)
    if nps2 and nps2 not in chosen:
        chosen.append(nps2)
    if chosen:
        metafunc.parametrize("layout", chosen)
    else:
        metafunc.parametrize(
            "layout",
            [
                pytest.param(
                    None,
                    marks=pytest.mark.skip(
                        reason=f"No cpx, dpx, qpx or nps2 layout is supported here, "
                        f"available: {supported}"
                    ),
                )
            ],
        )


def device_layout(device):
    """Layout a device offers, as CPX_NPS4, or empty when its name is not a layout

    Args:
        device: Device dict from get_amd_gpu_devices_from_slices

    Returns:
        str: "<compute>_<memory>" upper-cased, or ""
    """
    try:
        _, compute, memory = dra_util.parse_partition_device_name(
            device.get("name", "")
        )
    except ValueError:
        return ""
    return f"{compute}_{memory}".upper()


def devices_by_gpu(node_name, devices=None):
    """Devices a node publishes, grouped by the GPU they belong to

    Args:
        node_name: Node whose ResourceSlice is read when devices is not given
        devices: Already-read devices to group instead

    Returns:
        dict: {pci_address: [device, ...]} in published order
    """
    if devices is None:
        devices = dra_util.get_amd_gpu_devices_from_slices(node_name=node_name)
    by_gpu = {}
    for device in devices:
        by_gpu.setdefault(dra_util.get_device_pci_address(device), []).append(device)
    return by_gpu


def cpx_outside_nps1(profiles):
    """First cpx layout in a memory mode other than nps1, or empty

    Args:
        profiles: Layouts the model supports

    Returns:
        str: Layout name, or ""
    """
    return next(
        iter(
            sorted(
                p for p in profiles
                if p.startswith("CPX") and not p.endswith("_NPS1")
            )
        ),
        "",
    )


def gpu_node_supporting(gpu_cluster, wanted):
    """First GPU node whose model supports, and the driver advertises, what wanted asks for

    Args:
        gpu_cluster: Cluster object whose cluster_nodes are inspected
        wanted: Callable taking the node's claimable layouts (supported by the model and
            advertised by the driver) and returning what the caller needs from them, or a
            falsy value when the node will not do

    Returns:
        Tuple of (node name, whatever wanted returned), or ("", None)
    """
    for node in gpu_cluster.cluster_nodes:
        if not node.is_gpu_node():
            continue
        profiles = set(claimable_profiles(node.gpu_series))
        chosen = wanted(profiles)
        if chosen:
            return node.host_name, chosen
    return "", None


def device_for_layout(node_name, layout, pci_address=None):
    """First advertised device offering a layout, optionally on one GPU

    Args:
        node_name: Node whose ResourceSlice is read
        layout: Layout name such as CPX_NPS1
        pci_address: Restrict to this GPU when given

    Returns:
        dict: Device dict, or None when the layout is not advertised there
    """
    for device in dra_util.get_amd_gpu_devices_from_slices(node_name=node_name):
        if pci_address and dra_util.get_device_pci_address(device) != pci_address:
            continue
        if device_layout(device) == layout:
            return device
    return None


def start_claimed_pod(
    namespace, environment, claim_name, pod_name, selector, node_name,
    image=None,
):
    """Create a ResourceClaim selecting one layout and a Pod that uses it

    Args:
        namespace: Namespace for both objects
        environment: Test environment
        claim_name: Name for the ResourceClaim
        pod_name: Name for the Pod
        selector: CEL expression choosing the device
        node_name: Node the Pod is pinned to
        image: Container image, defaulting to the small test image
    """
    ret_code, _, ret_stderr = dra_util.create_resource_claim(
        claim_name, namespace, dra_util.DEVICE_CLASS_NAME, selectors=[selector]
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to create {claim_name}: {ret_stderr}"
    )
    ret_code, _, ret_stderr = dra_util.create_pod_with_resource_claim(
        pod_name,
        namespace,
        claim_name,
        image=image or dra_util.TEST_POD_IMAGE,
        node_selector={"kubernetes.io/hostname": node_name},
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to create {pod_name}: {ret_stderr}"
    )


def scheduler_decision(pod_name, namespace):
    """Wait for the scheduler to place or refuse a Pod, summarising the outcome

    Args:
        pod_name: Name of the Pod
        namespace: Namespace of the Pod

    Returns:
        Tuple of (decided, summary) with the phase and node, not the whole Pod
    """
    decided, pod = dra_util.wait_for_scheduler_decision(pod_name, namespace)
    status = pod.get("status", {})
    return decided, (
        f"phase={status.get('phase')}, "
        f"node={pod.get('spec', {}).get('node_name')}"
    )


def read_claim_devices(claim_name, namespace, environment):
    """Devices a ResourceClaim holds, failing if the claim itself could not be read

    An unread claim and an unallocated one both look like no devices, so the read is
    asserted before the answer is used.

    Args:
        claim_name: Name of the ResourceClaim
        namespace: Namespace of the ResourceClaim
        environment: Test environment

    Returns:
        set: Device names the claim holds
    """
    claim = dra_util.get_resource_claim(claim_name, namespace)
    K8Helper.triage(
        environment, claim is not None, f"ResourceClaim {claim_name} could not be read"
    )
    return dra_util.get_allocated_devices(claim)


def pinned_layout_selector(device):
    """CEL selecting this device's layout on the one GPU it belongs to

    Built from the values the slice publishes rather than strings written by hand, so
    the request cannot miss on letter case.

    Args:
        device: Device dict from get_amd_gpu_devices_from_slices

    Returns:
        str: CEL expression for create_resource_claim's selectors
    """
    attributes = device.get("attributes", {})
    return (
        f'device.attributes["{dra_util.DRIVER_NAME}"].computePartition == '
        f'"{attributes.get("computePartition")}" && '
        f'device.attributes["{dra_util.DRIVER_NAME}"].memoryPartition == '
        f'"{attributes.get("memoryPartition")}" && '
        f'device.attributes["{dra_util.DRIVER_NAME}"].pciAddr == '
        f'"{dra_util.get_device_pci_address(device)}"'
    )


def extended_resource_names(api_version, spx_class_name):
    """{DeviceClass name: extendedResourceName or None} for the two GPU DeviceClasses

    Read together, since the gate moves the name from one to the other and the two
    objects are updated separately.

    Args:
        api_version: DRA API version
        spx_class_name: Name of the whole-GPU DeviceClass the gate creates

    Returns:
        dict: Name per DeviceClass, None when the class or the field is absent
    """
    names = {}
    for class_name in (dra_util.DEVICE_CLASS_NAME, spx_class_name):
        _, _, device_class = dra_util.verify_device_class_exists(api_version, class_name)
        names[class_name] = (device_class or {}).get("spec", {}).get(
            "extendedResourceName"
        )
    return names


def first_non_partitionable_node(gpu_cluster):
    """First GPU node whose series declares no partition profiles, or None

    Args:
        gpu_cluster: Cluster object whose cluster_nodes are inspected

    Returns:
        Cluster node, or None when every GPU series on the cluster can be partitioned
    """
    return next(
        (
            node
            for node in gpu_cluster.cluster_nodes
            if node.is_gpu_node()
            and not amdgpu_util.get_gpu_features_by_series(node.gpu_series).get("partition_profiles", [])
        ),
        None,
    )


def operator_lacks_extended_resource(environment) -> bool:
    """Whether the operator release is known not to map amd.com/gpu onto the DeviceClasses

    That release has no operator field for deviceClass.extendedResourceName and does not
    create the whole-GPU DeviceClass, so cases that need it cannot pass through it. Keyed
    on the version rather than on what is observed, so a fault on any other release still
    fails.
    """
    return (environment.gpu_operator_version or "").split("-")[0] == "v1.5.1"


def skip_if_operator_lacks_extended_resource(environment):
    """Skip a case that needs amd.com/gpu mapped onto the DeviceClasses, on the release that cannot"""
    if operator_lacks_extended_resource(environment):
        version = (environment.gpu_operator_version or "").split("-")[0]
        pytest.skip(
            f"GPU operator {version} cannot set extendedResourceName or create "
            f"{dra_util.DEVICE_CLASS_NAME}-spx (fixed in gpu-operator PR #1678); "
            f"covered by the Helm chart install instead"
        )


def check_non_partitionable_gpu(
    environment, request, namespace: str, node, serves_extended_resource=True
) -> None:
    """Check the AutoPartition gate, once on, leaves a GPU series that cannot be partitioned alone

    Reads what the node publishes, then runs a whole-GPU claim, a claim for a cpx device
    and an amd.com/gpu Pod, all pinned to the node. The amd.com/gpu Pod goes through the
    whole-GPU DeviceClass, whose selector also accepts a device with no computePartition.
    Failures go through K8Helper.triage.

    Equivalent kubectl commands:
        kubectl get resourceslices -o yaml
        kubectl get resourceclaims -n <namespace> -o yaml

    Args:
        environment: Test environment
        request: pytest request, for the cleanup finalizer
        namespace: Namespace the claims and Pods are created in
        node: Cluster node whose GPU series cannot be partitioned
        serves_extended_resource: False on a release that cannot map amd.com/gpu onto the
            DeviceClasses, which leaves out the amd.com/gpu Pod
    """
    target_node = node.host_name
    published, _ = dra_util.wait_until(
        lambda: (bool(devices_by_gpu(target_node)), f"no devices published on {target_node}"),
        f"devices published on {target_node}",
    )
    K8Helper.triage(environment, published, f"With AutoPartition on, {target_node} publishes no devices")

    by_gpu = devices_by_gpu(target_node)
    devices = [device for gpu_devices in by_gpu.values() for device in gpu_devices]
    names = sorted(device["name"] for device in devices)
    Logger.info(f"{target_node} ({node.gpu_series}) advertises {len(devices)} device(s) on {len(by_gpu)} GPU(s): {names}")
    hardware_gpus = node.num_physical_gpus or node.num_gpus
    K8Helper.triage(
        environment,
        len(by_gpu) == hardware_gpus,
        f"With AutoPartition on, {target_node} publishes devices for {len(by_gpu)} GPU(s), "
        f"the node has {hardware_gpus}",
    )
    K8Helper.triage(
        environment,
        all(len(gpu_devices) == 1 for gpu_devices in by_gpu.values())
        and all(
            dra_util.classify_device(device) == dra_util.DEVICE_SHAPE_FULL_GPU
            and "computePartition" not in device["attributes"]
            for device in devices
        ),
        f"With AutoPartition on, {target_node} ({node.gpu_series}) advertises {names}, expected "
        f"one whole-GPU device per GPU and no partition devices",
    )

    whole_claim, whole_pod = "non-partitionable-whole-claim", "non-partitionable-whole-pod"
    cpx_claim, cpx_pod = "non-partitionable-cpx-claim", "non-partitionable-cpx-pod"
    pod_names, claim_names = [whole_pod, cpx_pod], [whole_claim, cpx_claim]
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(namespace, pod_names=pod_names, claim_names=claim_names)
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(namespace, pod_names=pod_names, claim_names=claim_names)
    )

    ret_code, _, ret_stderr = dra_util.create_resource_claim(whole_claim, namespace, dra_util.DEVICE_CLASS_NAME)
    K8Helper.triage(environment, ret_code == 0, f"Failed to create {whole_claim}: {ret_stderr}")
    ret_code, _, ret_stderr = dra_util.create_pod_with_resource_claim(
        whole_pod, namespace, whole_claim, image=dra_util.TEST_POD_IMAGE,
        node_selector={"kubernetes.io/hostname": target_node},
    )
    K8Helper.triage(environment, ret_code == 0, f"Failed to create {whole_pod}: {ret_stderr}")
    failed_pods = k8_util.k8_check_pod_running(namespace, [common.PodInfo(whole_pod, 1, 1)])
    K8Helper.triage(
        environment,
        not failed_pods,
        f"A whole-GPU claim did not run on {target_node} with AutoPartition on - {failed_pods}",
    )
    dra_util.cleanup_pods_and_claims(namespace, pod_names=[whole_pod], claim_names=[whole_claim])

    start_claimed_pod(
        namespace, environment, cpx_claim, cpx_pod,
        f'device.attributes["{dra_util.DRIVER_NAME}"].computePartition == "cpx"', target_node,
    )
    decided, detail = scheduler_decision(cpx_pod, namespace)
    K8Helper.triage(environment, decided, f"The scheduler did not place or refuse {cpx_pod} within the wait - {detail}")
    cpx_devices = read_claim_devices(cpx_claim, namespace, environment)
    K8Helper.triage(
        environment,
        not cpx_devices,
        f"A cpx claim on {target_node} ({node.gpu_series}), which cannot be partitioned, was given {sorted(cpx_devices)}",
    )

    if not serves_extended_resource:
        Logger.info(
            f"✓ AutoPartition on changed nothing for {node.gpu_series} on {target_node}; the "
            f"{DEFAULT_EXTENDED_RESOURCE} Pod is left out on this release, which cannot map it"
        )
        return

    spx_class_name = f"{dra_util.DEVICE_CLASS_NAME}-spx"
    extended_pod = "non-partitionable-extended-resource-pod"
    dra_util.cleanup_pods_and_claims(namespace, pod_names=[extended_pod])
    request.addfinalizer(lambda: dra_util.cleanup_pods_and_claims(namespace, pod_names=[extended_pod]))
    ret_code, _, ret_stderr = dra_util.create_pod_with_extended_resource(
        extended_pod, namespace, DEFAULT_EXTENDED_RESOURCE, image=dra_util.TEST_POD_IMAGE,
        node_selector={"kubernetes.io/hostname": target_node},
    )
    K8Helper.triage(environment, ret_code == 0, f"Failed to create {extended_pod}: {ret_stderr}")
    failed_pods = k8_util.k8_check_pod_running(namespace, [common.PodInfo(extended_pod, 1, 1)])
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{DEFAULT_EXTENDED_RESOURCE} Pod did not reach Running on {target_node} ({node.gpu_series}), "
        f"whose devices carry no computePartition, with AutoPartition on - {failed_pods}",
    )
    claims = dra_util.list_resource_claims_owned_by_pod(namespace, extended_pod, strict=True)
    K8Helper.triage(
        environment,
        len(claims) == 1,
        f"{extended_pod} has {len(claims)} generated ResourceClaim(s), expected 1",
    )
    named_classes = {
        request_spec.get("exactly", request_spec).get("deviceClassName")
        for request_spec in claims[0].get("spec", {}).get("devices", {}).get("requests", [])
    }
    K8Helper.triage(
        environment,
        named_classes == {spx_class_name},
        f"The claim generated for {DEFAULT_EXTENDED_RESOURCE} names DeviceClass "
        f"{sorted(named_classes)}, expected {spx_class_name}",
    )
    allocated = dra_util.get_allocated_devices(claims[0])
    K8Helper.triage(
        environment,
        len(allocated) == 1 and allocated <= set(names),
        f"The claim generated for {DEFAULT_EXTENDED_RESOURCE} holds {sorted(allocated)}, "
        f"expected one of the node's whole-GPU devices {names}",
    )
    Logger.info(f"✓ AutoPartition on changed nothing for {node.gpu_series} on {target_node}")


def check_multi_device_claim(environment, request, gpu_cluster, namespace: str) -> None:
    """Check one claim for several devices gets one from each GPU, whole or partitioned

    Claims four spx devices, then four cpx devices, each pinned to a node that supports both
    layouts and has four GPUs. Failures go through K8Helper.triage, and the case skips when
    no node qualifies.

    Equivalent kubectl commands:
        kubectl get resourceclaims -n <namespace> -o yaml
        kubectl get resourceslices -o yaml

    Args:
        environment: Test environment
        request: pytest request, for the cleanup finalizers
        gpu_cluster: Testbed node list, used to find a node with four or more GPUs
        namespace: Namespace the claim and Pod are created in
    """
    count, layouts = 4, ("SPX_NPS1", "CPX_NPS1")

    target_node, _ = gpu_node_supporting(
        gpu_cluster, lambda profiles: set(layouts) <= profiles
    )
    if not target_node:
        pytest.skip(f"No node supports both {layouts[0]} and {layouts[1]}")
    gpus = devices_by_gpu(target_node)
    if len(gpus) < count:
        pytest.skip(f"Node {target_node} advertises {len(gpus)} GPU(s); this case needs {count}")

    claim_name, pod_name = "multi-device-claim", "multi-device-pod"
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(namespace, pod_names=[pod_name], claim_names=[claim_name])
    request.addfinalizer(lambda: dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment))
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace, pod_names=[pod_name], claim_names=[claim_name]
        )
    )

    for layout in layouts:
        compute, memory = layout.lower().split("_")
        driver = f'device.attributes["{dra_util.DRIVER_NAME}"]'
        ret_code, _, ret_stderr = dra_util.create_resource_claim(
            claim_name, namespace, dra_util.DEVICE_CLASS_NAME, device_count=count,
            selectors=[f'{driver}.computePartition == "{compute}" && {driver}.memoryPartition == "{memory}"'],
        )
        K8Helper.triage(
            environment, ret_code == 0, f"Failed to create {claim_name} for {count} {layout}: {ret_stderr}"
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
            f"{pod_name} claiming {count} {layout} devices did not reach Running - {failed_pods}",
        )

        given = read_claim_devices(claim_name, namespace, environment)
        published = {
            device["name"]: device
            for device in dra_util.get_amd_gpu_devices_from_slices(node_name=target_node)
        }
        held = [published.get(name) for name in sorted(given)]
        held_gpus = {dra_util.get_device_pci_address(device) for device in held if device}
        K8Helper.triage(
            environment,
            len(given) == count
            and all(device and device_layout(device) == layout for device in held)
            and len(held_gpus) == count,
            f"{claim_name} for {count} {layout} devices was given {sorted(given)}, expected "
            f"{count} {layout} devices on {count} different GPUs",
        )

        node_modes = dra_util.read_gpu_partition_modes(gpu_cluster, target_node)
        in_layout = {pci for pci, modes in node_modes.items() if "_".join(modes) == layout}
        K8Helper.triage(
            environment,
            held_gpus <= in_layout,
            f"Node {target_node} reports GPUs {sorted(held_gpus - in_layout)} outside {layout} "
            f"after {claim_name} was prepared; it reports {node_modes}",
        )
        Logger.info(f"✓ {count} {layout} devices on {count} different GPUs from one claim")
        dra_util.cleanup_pods_and_claims(namespace, pod_names=[pod_name], claim_names=[claim_name])


def skip_if_device_config_manager_deployed(environment) -> None:
    """Skip the calling module when Device Config Manager is deployed

    It also changes the partition layout, so it must not share a node with AutoPartition.
    Any deployment blocks the module whatever phase its Pods are in: one that is Pending
    or restarting now can be Running once the gate is on. A failed lookup blocks it too,
    since it cannot show the cluster is clear.

    Args:
        environment: Test environment, the namespace is the GPU operator's
    """
    namespace = environment.gpu_operator_namespace
    ret_code, dcm_pods = k8_util.k8_get_pods(namespace, pod_name_pattern="device-config-manager")
    if ret_code != 0:
        pytest.skip(
            f"Could not read {namespace} to rule out Device Config Manager, which must not "
            f"share a node with AutoPartition"
        )
    if dcm_pods:
        pytest.skip(
            f"Device Config Manager is deployed here "
            f"({[pod['metadata']['name'] for pod in dcm_pods]}); it also changes the "
            f"partition layout and must not share a node with AutoPartition"
        )


def check_start_state(environment, gpu_cluster) -> None:
    """Fail when an earlier test or run left the cluster in a state this test cannot start from

    Fails, not repairs, so the earlier cause is not hidden behind a misleading failure here.
    It does not use K8Helper.triage: a tech-support bundle per test would repeat the same
    cause. Checked, cheapest first:
      1. The AutoPartition gate is on
      2. No GPU node is cordoned or tainted by a cleanup that failed
      3. Every GPU is back in its end state, read from the node

    Args:
        environment: Test environment
        gpu_cluster: Cluster object whose cluster_nodes are inspected
    """
    # Waited for, not read once: the plugin restarts when a test restores the DeviceConfig,
    # and its devices are unpublished while it does
    enabled, detail = dra_util.wait_until(
        lambda: (
            dra_util.is_auto_partition_enabled(),
            "no published device carries computePartition",
        ),
        "AutoPartition in effect at the start of the test",
        timeout=120,
    )
    if not enabled:
        pytest.fail(
            f"AutoPartition is not in effect at the start of the test, so an earlier test "
            f"did not restore the gate: {detail}",
            pytrace=False,
        )

    # The GPU nodes are the ones the testbed detected by hardware, not the ones carrying the
    # NFD label: the standalone Helm testbed has no node labeller, so the label finds nothing
    gpu_node_names = {node.host_name for node in gpu_cluster.cluster_nodes if node.is_gpu_node()}
    ret_code, cluster_nodes = k8_util.k8_get_nodes()
    if ret_code != 0 or not cluster_nodes:
        pytest.fail("Could not read the cluster nodes to check their state", pytrace=False)
    gpu_nodes = [node for node in cluster_nodes if node["metadata"]["name"] in gpu_node_names]
    if not gpu_nodes:
        pytest.fail(
            f"None of the testbed's GPU nodes {sorted(gpu_node_names)} is in the cluster's "
            f"node list, so their state cannot be checked",
            pytrace=False,
        )
    unmatched = sorted(gpu_node_names - {node["metadata"]["name"] for node in gpu_nodes})
    if unmatched:
        Logger.warning(f"GPU node(s) {unmatched} are not in the cluster's node list; not checked")
    marked = [
        node["metadata"]["name"]
        for node in gpu_nodes
        if (node.get("spec") or {}).get("unschedulable")
        or any(
            taint.get("key") == dra_util.NODE_UNUSABLE_TAINT_KEY
            for taint in (node.get("spec") or {}).get("taints") or []
        )
    ]
    if marked:
        pytest.fail(
            f"GPU node(s) {marked} are cordoned or tainted {dra_util.NODE_UNUSABLE_TAINT_KEY}: "
            f"an earlier cleanup could not restore them",
            pytrace=False,
        )

    problems = {}
    for node in gpu_cluster.cluster_nodes:
        if not node.is_gpu_node():
            continue
        try:
            modes = dra_util.read_gpu_partition_modes(gpu_cluster, node.host_name)
        except RuntimeError as e:
            problems[node.host_name] = f"modes could not be read: {e}"
            continue
        left = {
            pci: f"{compute}_{memory}"
            for pci, (compute, memory) in modes.items()
            if not dra_util.is_gpu_end_state(compute, memory)
        }
        if left:
            problems[node.host_name] = f"GPUs not in SPX_NPS1: {left}"
    if problems:
        pytest.fail(
            f"The GPU layout is not the unpartitioned start state, left by an earlier test "
            f"or run: {problems}",
            pytrace=False,
        )


def check_advertises_partition_devices(environment, gpu_cluster, images) -> None:
    """Check that the AutoPartition gate advertises the layouts each GPU's model supports.

    The expected set is the model's partition_profiles in amdgpu-features.json, which does not
    depend on the driver or on the GPU's current mode.

    Args:
        environment: Test environment
        gpu_cluster: Cluster object whose cluster_nodes are inspected
        images: Image manifest entries, as the images fixture returns them
    """
    slices = dra_util.get_resource_slices()
    dra_driver_version = dra_util.get_dra_driver_version(images)

    for node in gpu_cluster.cluster_nodes:
        if not node.is_gpu_node():
            continue
        node_name = node.host_name

        supported = {
            profile.upper()
            for profile in amdgpu_util.get_gpu_features_by_series(node.gpu_series).get(
                "partition_profiles", []
            )
        }

        devices = dra_util.get_amd_gpu_devices_from_slices(slices, node_name=node_name)
        K8Helper.triage(
            environment,
            bool(devices),
            f"No devices published for node name '{node_name}'",
        )

        by_gpu = devices_by_gpu(node_name, devices)
        hardware_gpus = node.num_physical_gpus or node.num_gpus
        K8Helper.triage(
            environment,
            len(by_gpu) == hardware_gpus,
            f"Node {node_name} publishes devices for {len(by_gpu)} GPU(s), the node has {hardware_gpus}",
        )

        if not supported:
            for pci_address, gpu_devices in by_gpu.items():
                K8Helper.triage(
                    environment,
                    len(gpu_devices) == 1,
                    f"Node {node_name}: {node.gpu_series} cannot be partitioned but "
                    f"GPU {pci_address} advertises {len(gpu_devices)} devices",
                )
            Logger.info(f"✓ Node {node_name}: {node.gpu_series} advertised whole GPUs")
            continue

        for pci_address, gpu_devices in by_gpu.items():
            names = sorted(device.get("name", "") for device in gpu_devices)
            Logger.info(
                f"Node {node_name} GPU {pci_address} advertises {names}, "
                f"{node.gpu_series} supports {sorted(supported)}"
            )
            advertised = set()
            for device in gpu_devices:
                dra_util.validate_auto_partition_attributes(
                    device, environment, node.gpu_series, dra_driver_version
                )
                layout_of_device = device_layout(device)
                K8Helper.triage(
                    environment,
                    bool(layout_of_device),
                    f"Node {node_name}: device name '{device.get('name')}' does not "
                    f"split into a layout",
                )
                advertised.add(layout_of_device)

            missing = sorted(supported - advertised)
            unexpected = sorted(advertised - supported)
            K8Helper.triage(
                environment,
                not missing and not unexpected,
                f"Node {node_name}: GPU {pci_address} advertises {names}; {node.gpu_series} "
                f"supports {sorted(supported)}, missing {missing}, unexpected {unexpected}",
            )

            # memory, computeUnits and simdUnits are the GPU's total on every device, and the share
            # of one partition is the capacity's requestPolicy.default. The spx device is the
            # reference for the total, so a GPU that does not advertise one has nothing to compare
            spx_device = next(
                (d for d in gpu_devices if d.get("attributes", {}).get("computePartition") == "spx"),
                None,
            )
            if spx_device is None:
                Logger.info(
                    f"  ⓘ Node {node_name} GPU {pci_address}: no spx device is advertised, so the "
                    f"capacities are not compared with the GPU's total"
                )
            for capacity_name in ("memory", "computeUnits", "simdUnits") if spx_device else ():
                key = f"gpu.amd.com/{capacity_name}"
                whole_gpu_value = dra_util.quantity_to_bytes(spx_device.get("capacity", {}).get(key))
                if not whole_gpu_value:
                    Logger.info(
                        f"  ⓘ Node {node_name} GPU {pci_address}: the spx device publishes no readable "
                        f"{capacity_name}, so the other devices' {capacity_name} is not compared"
                    )
                    continue
                for device in gpu_devices:
                    capacity = device.get("capacity", {})
                    value = dra_util.quantity_to_bytes(capacity.get(key))
                    partitions = dra_util.quantity_to_bytes(capacity.get("gpu.amd.com/partitions"))
                    if not value or not partitions:
                        continue  # 0 means the driver could not read the value
                    K8Helper.triage(
                        environment,
                        abs(value - whole_gpu_value) <= max(CAPACITY_TOLERANCE * whole_gpu_value, 1),
                        f"Node {node_name}: device {device.get('name')} publishes {capacity_name} "
                        f"{capacity.get(key)}, but the GPU's total is {spx_device['capacity'].get(key)}; "
                        f"the value should be the GPU's total on every device",
                    )
                    if partitions == 1:
                        continue
                    share_published = device.get("capacity_defaults", {}).get(key)
                    share = dra_util.quantity_to_bytes(share_published)
                    K8Helper.triage(
                        environment,
                        share is not None,
                        f"Node {node_name}: device {device.get('name')} spans {partitions} partitions but "
                        f"publishes no requestPolicy.default for {capacity_name}, which carries the "
                        f"share of one partition",
                    )
                    if not share:
                        continue  # 0 means the driver could not read the value
                    expected_share = whole_gpu_value / partitions
                    K8Helper.triage(
                        environment,
                        abs(share - expected_share) <= max(CAPACITY_TOLERANCE * expected_share, 1),
                        f"Node {node_name}: device {device.get('name')} publishes a per-partition "
                        f"{capacity_name} of {share_published} across {partitions} partition(s), but the "
                        f"GPU's total {spx_device['capacity'].get(key)} divided by {partitions} gives "
                        f"a share that is not within {CAPACITY_TOLERANCE:.0%} of that",
                    )

        counter_sets = {
            counter_set.get("name", "")
            for slice_obj in slices or []
            if slice_obj.get("spec", {}).get("driver") == dra_util.DRIVER_NAME
            and slice_obj.get("spec", {}).get("nodeName") == node_name
            for counter_set in (slice_obj.get("spec", {}).get("sharedCounters") or [])
        }
        Logger.info(f"Node {node_name} publishes counter sets {sorted(counter_sets)}")
        K8Helper.triage(
            environment,
            len(counter_sets) == len(by_gpu),
            f"Node {node_name} publishes {len(counter_sets)} counter set(s) for "
            f"{len(by_gpu)} GPU(s), expected one each",
        )
        misnamed = sorted(
            name for name in counter_sets if not re.fullmatch(r"gpu-\d+-mutex", name)
        )
        K8Helper.triage(
            environment,
            not misnamed,
            f"Node {node_name}: counter set(s) {misnamed} do not match gpu-<index>-mutex",
        )


def check_claim_repartitions_gpu(environment, request, gpu_cluster, namespace, layout) -> None:
    """Check that a claim repartitions the GPU, and the layout is shared up to its count.

    Args:
        environment: Test environment
        request: Pytest request, used to register the cleanup
        gpu_cluster: Cluster object whose cluster_nodes are inspected
        namespace: Namespace the claims and Pods are created in
        layout: Layout under test
    """

    target_node, _ = gpu_node_supporting(gpu_cluster, lambda profiles: layout in profiles)
    if not target_node:
        pytest.skip(f"No node on this cluster supports {layout}")

    candidates = [
        device
        for device in dra_util.get_amd_gpu_devices_from_slices(node_name=target_node)
        if device_layout(device) == layout
    ]
    K8Helper.triage(
        environment,
        bool(candidates),
        f"Node {target_node} advertises no device for {layout}",
    )

    target = candidates[0]
    target_pci = dra_util.get_device_pci_address(target)
    partitions = target.get("capacity", {}).get("gpu.amd.com/partitions")
    K8Helper.triage(
        environment,
        str(partitions).isdigit() and int(partitions) > 0,
        f"Device {target.get('name')} publishes partitions capacity '{partitions}', "
        f"expected a positive number",
    )
    partitions = int(partitions)
    Logger.info(
        f"Node {target_node} GPU {target_pci} offers {layout} with "
        f"{partitions} partition(s), via {target.get('name')}"
    )

    prefix = f"share-{layout.lower().replace('_', '-')}"
    claim_names = [f"{prefix}-claim-{index}" for index in range(partitions + 1)]
    pod_names = [f"{prefix}-pod-{index}" for index in range(partitions + 1)]

    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(
        namespace, pod_names=pod_names, claim_names=claim_names
    )

    devices_on_target = {
        device.get("name")
        for device in dra_util.get_amd_gpu_devices_from_slices(node_name=target_node)
        if dra_util.get_device_pci_address(device) == target_pci
    }
    held = [
        f"{claim['metadata']['namespace']}/{claim['metadata']['name']}"
        for claim in dra_util.list_resource_claims(strict=True)
        for result in (
            (claim.get("status", {}).get("allocation") or {}).get("devices") or {}
        ).get("results", [])
        if result.get("pool") == target_node
        and result.get("device") in devices_on_target
    ]
    K8Helper.triage(
        environment,
        not held,
        f"GPU {target_pci} on {target_node} is already held by claim(s) "
        f"{sorted(set(held))}; this case needs it idle to repartition it",
    )

    selector = pinned_layout_selector(target)

    request.addfinalizer(
        lambda: dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment)
    )
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace, pod_names=pod_names, claim_names=claim_names
        )
    )

    def start_claim(index, image):
        start_claimed_pod(
            namespace, environment, claim_names[index], pod_names[index], selector,
            target_node, image,
        )

    # The first Pod reads its own partition, so it needs an image carrying amd-smi
    start_claim(0, dra_util.AMD_SMI_POD_IMAGE)
    # Allow for an image pull
    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(pod_names[0], 1, 1)], sleep_time=20, total_attempts=45
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{pod_names[0]} claiming {layout} did not reach Running - {failed_pods}",
    )

    claim = dra_util.get_resource_claim(claim_names[0], namespace) or {}
    allocated = dra_util.get_allocated_devices(claim)
    K8Helper.triage(
        environment,
        len(allocated) == 1 and bool(claim.get("status", {}).get("reservedFor")),
        f"{claim_names[0]} holds {sorted(allocated)} and is reserved for "
        f"{claim.get('status', {}).get('reservedFor')}, expected one device reserved "
        f"for its Pod",
    )

    node_modes = dra_util.read_gpu_partition_modes(gpu_cluster, target_node)
    K8Helper.triage(
        environment,
        target_pci in node_modes,
        f"GPU {target_pci} from the ResourceSlice is not among the GPUs {target_node} "
        f"reports: {sorted(node_modes)}",
    )
    node_layout = "_".join(node_modes[target_pci])
    K8Helper.triage(
        environment,
        node_layout == layout,
        f"Node {target_node} reports GPU {target_pci} in '{node_layout}' after a "
        f"{layout} claim was prepared, expected '{layout}'",
    )

    # Layout as seen from inside the workload container
    ret_code, output, ret_stderr = k8_util.exec_command_in_pod(
        namespace, ["amd-smi", "partition", "-c", "--json"], pod_names[0]
    )
    K8Helper.triage(
        environment,
        ret_code == 0,
        f"Failed to run amd-smi in {pod_names[0]}: {ret_stderr}",
    )
    try:
        seen = amdgpu_util.parse_amd_smi_partitions(output)
    except ValueError as e:
        seen = {}
        K8Helper.triage(environment, False, f"{pod_names[0]}: {e}")
    K8Helper.triage(
        environment,
        bool(seen) and set(seen.values()) == {layout},
        f"amd-smi in {pod_names[0]} reports {seen}, expected every entry to be "
        f"{layout}; the container was given the whole GPU rather than a partition",
    )

    # A GPU with no sysfs product_name is published under the AMD SMI market name
    sysfs_gpus = node_collector.collect_gpu_hardware_info_by_sysfs(gpu_cluster, target_node).get("gpus", {})
    K8Helper.triage(
        environment,
        target_pci in sysfs_gpus,
        f"GPU {target_pci} is not among the GPUs {target_node} reports: {sorted(sysfs_gpus)}",
    )
    if sysfs_gpus[target_pci].get("product_name", "").strip():
        Logger.info(f"GPU {target_pci} has a sysfs product_name, so its product name is not compared with amd-smi")
    else:
        ret_code, smi_output, smi_stderr = k8_util.exec_command_in_pod(
            namespace, ["amd-smi", "static", "--json"], pod_names[0]
        )
        K8Helper.triage(environment, ret_code == 0, f"Failed to run amd-smi static in {pod_names[0]}: {smi_stderr}")
        smi_data = json.loads(smi_output)
        market_names = {
            gpu.get("asic", {}).get("market_name") or "" for gpu in smi_data.get("gpu_data", [])
        } - {""}
        K8Helper.triage(
            environment,
            len(market_names) == 1,
            f"amd-smi in {pod_names[0]} reports market names {sorted(market_names)} for GPU "
            f"{target_pci}, expected exactly one",
        )
        market_name = next(iter(market_names))
        published_name = target.get("attributes", {}).get("productName") or ""
        K8Helper.triage(
            environment,
            re.sub(r"[^a-z0-9]", "", published_name.lower()) == re.sub(r"[^a-z0-9]", "", market_name.lower()),
            f"GPU {target_pci} on {target_node} has no sysfs product_name, so the driver should "
            f"publish the AMD SMI market name, but it publishes '{published_name}' and amd-smi in "
            f"{pod_names[0]} reports '{market_name}'",
        )

    for index in range(1, partitions):
        start_claim(index, dra_util.TEST_POD_IMAGE)
    sharing_pods = [common.PodInfo(name, 1, 1) for name in pod_names[:partitions]]
    failed_pods = k8_util.k8_check_pod_running(namespace, sharing_pods)
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{partitions} Pods claiming {layout} should all run on GPU {target_pci} - "
        f"{failed_pods}",
    )

    start_claim(partitions, dra_util.TEST_POD_IMAGE)
    decided, detail = scheduler_decision(pod_names[partitions], namespace)
    K8Helper.triage(
        environment,
        decided,
        f"The scheduler neither placed nor refused {pod_names[partitions]}, so whether "
        f"GPU {target_pci} refused a {partitions + 1}th {layout} claim is unknown - "
        f"{detail}",
    )
    Logger.info(
        f"The {partitions + 1}th {layout} claim on GPU {target_pci}: {detail}"
    )
    extra_devices = read_claim_devices(claim_names[partitions], namespace, environment)
    extra_on_target = devices_on_target & extra_devices
    K8Helper.triage(
        environment,
        not extra_on_target,
        f"A {partitions + 1}th {layout} claim was given {sorted(extra_on_target)} on "
        f"GPU {target_pci}, which already holds {partitions} and is full",
    )

    Logger.info(
        f"✓ GPU {target_pci} was repartitioned to {layout} and shared by "
        f"{partitions} Pods, the next was not"
    )


def check_one_layout_per_gpu(environment, request, gpu_cluster, namespace) -> None:
    """Check that a GPU holds one compute layout at a time, even while it is being repartitioned.

    The second layout is claimed right after the first, so the scheduler must refuse it before
    the GPU has changed. With two GPUs, the other one is shown to be unaffected. Once the first
    claim is released the second must run and put the GPU back in its layout.

    Args:
        environment: Test environment
        request: Pytest request, used to register the cleanup
        gpu_cluster: Cluster object whose cluster_nodes are inspected
        namespace: Namespace the claims and Pods are created in
    """
    held_layout, free_layout = "CPX_NPS1", "SPX_NPS1"

    target_node, _ = gpu_node_supporting(
        gpu_cluster, lambda profiles: {held_layout, free_layout} <= profiles
    )
    if not target_node:
        pytest.skip(f"No node supports both {held_layout} and {free_layout}")

    by_gpu = devices_by_gpu(target_node)
    gpus = sorted(by_gpu)
    K8Helper.triage(environment, bool(gpus), f"Node {target_node} advertises no GPU")
    first_gpu = gpus[0]
    # A second GPU adds the "another GPU is unaffected" half; one GPU still shows the rest
    second_gpu = gpus[1] if len(gpus) > 1 else None

    cpx_device = device_for_layout(target_node, held_layout, first_gpu)
    spx_same_gpu = device_for_layout(target_node, free_layout, first_gpu)
    spx_other_gpu = (
        device_for_layout(target_node, free_layout, second_gpu) if second_gpu else None
    )
    K8Helper.triage(
        environment,
        all((cpx_device, spx_same_gpu)) and (not second_gpu or spx_other_gpu is not None),
        f"Node {target_node} does not advertise {held_layout} and {free_layout} on "
        f"{' and '.join(gpu for gpu in (first_gpu, second_gpu) if gpu)}",
    )

    names = {
        "held": ("one-layout-cpx-claim", "one-layout-cpx-pod", cpx_device),
        "blocked": ("one-layout-same-gpu-claim", "one-layout-same-gpu-pod", spx_same_gpu),
    }
    if second_gpu:
        names["other"] = ("one-layout-other-gpu-claim", "one-layout-other-gpu-pod", spx_other_gpu)
    claim_names = [claim for claim, _, _ in names.values()]
    pod_names = [pod for _, pod, _ in names.values()]

    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(
        namespace, pod_names=pod_names, claim_names=claim_names
    )
    request.addfinalizer(
        lambda: dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment)
    )
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace, pod_names=pod_names, claim_names=claim_names
        )
    )

    def start(key):
        claim_name, pod_name, device = names[key]
        start_claimed_pod(
            namespace, environment, claim_name, pod_name,
            pinned_layout_selector(device), target_node,
        )

    # The second layout is claimed at once, without waiting for the first Pod to run
    start("held")
    start("blocked")
    held_pod, blocked_pod = names["held"][1], names["blocked"][1]
    decided, detail = scheduler_decision(blocked_pod, namespace)
    K8Helper.triage(
        environment,
        decided,
        f"The scheduler neither placed nor refused {blocked_pod} - {detail}",
    )
    blocked_devices = read_claim_devices(names["blocked"][0], namespace, environment)
    K8Helper.triage(
        environment,
        not blocked_devices,
        f"A {free_layout} claim on GPU {first_gpu} was given {sorted(blocked_devices)} "
        f"while a {held_layout} claim holds that GPU",
    )

    # A Pod starts only once its claim is prepared, which is when the GPU is repartitioned, and
    # it does not go back from Running. Read after the decision, a Pod that is not Running yet
    # was not Running at the decision either, so the GPU had not finished changing
    ret_code, held_pods = k8_util.k8_get_pods(namespace, pod_name_pattern=held_pod)
    held_phase = (
        held_pods[0].get("status", {}).get("phase") if ret_code == 0 and held_pods else None
    )
    if held_phase and held_phase != "Running":
        Logger.info(
            f"Edge case exercised: the {free_layout} claim was refused while the {held_layout} "
            f"Pod was {held_phase}, before the GPU had finished changing"
        )
    else:
        Logger.info(
            f"Edge case not exercised: the {held_layout} Pod was already {held_phase}; "
            f"the refusal below still holds with the GPU repartitioned"
        )

    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(held_pod, 1, 1)]
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{held_layout} Pod on GPU {first_gpu} did not run - {failed_pods}",
    )
    blocked_devices = read_claim_devices(names["blocked"][0], namespace, environment)
    K8Helper.triage(
        environment,
        not blocked_devices,
        f"A {free_layout} claim on GPU {first_gpu} was given {sorted(blocked_devices)} "
        f"once the {held_layout} Pod was running",
    )

    if second_gpu:
        start("other")
        failed_pods = k8_util.k8_check_pod_running(
            namespace,
            [common.PodInfo(names[key][1], 1, 1) for key in ("held", "other")],
        )
        K8Helper.triage(
            environment,
            not failed_pods,
            f"GPU {first_gpu} on {held_layout} and GPU {second_gpu} on {free_layout} "
            f"should run at once - {failed_pods}",
        )

    Logger.info(f"Releasing the {held_layout} claim on GPU {first_gpu}")
    dra_util.cleanup_pods_and_claims(
        namespace, pod_names=[names["held"][1]], claim_names=[names["held"][0]]
    )
    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(blocked_pod, 1, 1)]
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{blocked_pod} did not run once GPU {first_gpu} was released - {failed_pods}",
    )

    # The GPU was left in the first layout when its Pod went away; the second claim has to
    # put it back, not just be handed a device
    node_modes = dra_util.read_gpu_partition_modes(gpu_cluster, target_node)
    K8Helper.triage(
        environment,
        first_gpu in node_modes,
        f"GPU {first_gpu} from the ResourceSlice is not among the GPUs {target_node} "
        f"reports: {sorted(node_modes)}",
    )
    node_layout = "_".join(node_modes[first_gpu])
    K8Helper.triage(
        environment,
        node_layout == free_layout,
        f"Node {target_node} reports GPU {first_gpu} in '{node_layout}' after the {free_layout} "
        f"claim ran on it, which had been in {held_layout}; expected '{free_layout}'",
    )

    Logger.info(
        f"✓ GPU {first_gpu} held one layout at a time"
        + (f" while GPU {second_gpu} held {free_layout}" if second_gpu else "")
    )


def check_memory_mode_per_node(environment, request, gpu_cluster, namespace) -> None:
    """Check that a node's memory mode taints and blocks other modes on that node only.

    One node is put into a memory mode other than nps1 by a claim. A layout that mode now
    blocks there must still run on a second node, whose own devices are tainted only for
    the memory mode its own claim sets.

    Args:
        environment: Test environment
        request: Pytest request, used to register the cleanup
        gpu_cluster: Cluster object whose cluster_nodes are inspected
        namespace: Namespace the claims and Pods are created in
    """
    free_layout = "CPX_NPS1"
    supported = {
        node.host_name: set(claimable_profiles(node.gpu_series))
        for node in gpu_cluster.cluster_nodes
        if node.is_gpu_node()
    }
    held_node = next(
        (n for n, p in supported.items() if free_layout in p and cpx_outside_nps1(p)), ""
    )
    free_node = next(
        (n for n, p in supported.items() if n != held_node and free_layout in p), ""
    )
    if not held_node or not free_node:
        pytest.skip(
            f"Needs two GPU nodes whose model supports {free_layout}, one of them a cpx "
            f"layout in another memory mode; found {sorted(supported)}"
        )
    held_layout = cpx_outside_nps1(supported[held_node])
    held_memory = held_layout.split("_")[1]
    free_memory = free_layout.split("_")[1]

    held_device = device_for_layout(held_node, held_layout)
    free_device = device_for_layout(free_node, free_layout)
    K8Helper.triage(
        environment,
        held_device is not None and free_device is not None,
        f"{held_node} does not advertise {held_layout}, or {free_node} does not advertise {free_layout}",
    )

    held_claim, held_pod = "per-node-held-claim", "per-node-held-pod"
    free_claim, free_pod = "per-node-free-claim", "per-node-free-pod"
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(
        namespace, pod_names=[held_pod, free_pod], claim_names=[held_claim, free_claim]
    )
    request.addfinalizer(
        lambda: dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment)
    )
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace, pod_names=[held_pod, free_pod], claim_names=[held_claim, free_claim]
        )
    )

    Logger.info(f"Putting {held_node} into {held_memory} with a {held_layout} claim")
    start_claimed_pod(
        namespace, environment, held_claim, held_pod,
        pinned_layout_selector(held_device), held_node,
    )
    # A memory-mode change reloads amdgpu
    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(held_pod, 1, 1)], sleep_time=20, total_attempts=45
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{held_layout} Pod did not run on {held_node}; a memory-mode change reloads "
        f"amdgpu and may have failed - {failed_pods}",
    )

    def conflict_tainted(node_name):
        return {
            entry["device"]
            for entry in dra_util.list_device_taints(node_name=node_name, strict=True)
            if any(
                taint.get("key") == "gpu.amd.com/memory-partition-conflict"
                and taint.get("effect") == "NoExecute"
                for taint in entry["taints"]
            )
        }

    settled, detail = dra_util.wait_until(
        lambda: (
            any(device_layout({"name": name}) == free_layout for name in conflict_tainted(held_node)),
            f"tainted on {held_node}: {sorted(conflict_tainted(held_node))}",
        ),
        f"{free_layout} tainted on {held_node}",
    )
    K8Helper.triage(
        environment,
        settled,
        f"With {held_node} in {held_memory}, its {free_layout} devices should be tainted "
        f"for the memory-mode conflict - {detail}",
    )

    # Nothing is claimed on this node yet, so only the other node's memory mode could taint it
    free_tainted = conflict_tainted(free_node)
    K8Helper.triage(
        environment,
        not free_tainted,
        f"{free_node} has memory-mode conflict taints {sorted(free_tainted)} before any claim "
        f"on it, although only {held_node} was put into {held_memory}",
    )

    Logger.info(f"Claiming {free_layout}, blocked on {held_node}, on {free_node}")
    start_claimed_pod(
        namespace, environment, free_claim, free_pod,
        pinned_layout_selector(free_device), free_node,
    )
    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(free_pod, 1, 1)]
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{free_layout} Pod did not run on {free_node} while {held_node} is in "
        f"{held_memory}; a memory mode should only restrict its own node - {failed_pods}",
    )
    K8Helper.triage(
        environment,
        read_claim_devices(free_claim, namespace, environment) == {free_device["name"]},
        f"The {free_layout} claim on {free_node} was not given {free_device['name']}",
    )
    # Its own claim has put it in its memory mode, so devices needing another mode are now
    # tainted, as they should be; the ones sharing its mode must not be
    own_mode_tainted = {
        name for name in conflict_tainted(free_node)
        if (device_layout({"name": name}) or "").endswith(f"_{free_memory}")
    }
    K8Helper.triage(
        environment,
        not own_mode_tainted,
        f"{free_node} is in {free_memory} but its {free_memory} devices {sorted(own_mode_tainted)} "
        f"carry memory-mode conflict taints",
    )

    for node_name, device, layout in (
        (held_node, held_device, held_layout),
        (free_node, free_device, free_layout),
    ):
        pci_address = dra_util.get_device_pci_address(device)
        node_modes = dra_util.read_gpu_partition_modes(gpu_cluster, node_name)
        K8Helper.triage(
            environment,
            pci_address in node_modes and "_".join(node_modes[pci_address]) == layout,
            f"Node {node_name} reports GPU {pci_address} in "
            f"'{'_'.join(node_modes.get(pci_address, ('', '')))}', expected '{layout}'",
        )

    Logger.info(
        f"✓ {held_node} in {held_memory} did not restrict {free_node}, which ran {free_layout}"
    )


def check_unsupported_layout(environment, request, gpu_cluster, namespace) -> None:
    """Check that a layout the hardware cannot provide is not quietly handed over.

    Args:
        environment: Test environment
        request: Pytest request, used to register the cleanup
        gpu_cluster: Cluster object whose cluster_nodes are inspected
        namespace: Namespace the claims and Pods are created in
    """

    slices = dra_util.get_resource_slices(strict=True)
    target_node, target_device = "", None
    compared = {}
    for node in gpu_cluster.cluster_nodes:
        if not node.is_gpu_node():
            continue
        supported = {
            profile.upper()
            for profile in amdgpu_util.get_gpu_features_by_series(node.gpu_series).get(
                "partition_profiles", []
            )
        }
        if not supported:
            Logger.info(
                f"Node {node.host_name}: amdgpu-features.json lists no partition "
                f"profiles for {node.gpu_series}, nothing to compare against"
            )
            continue

        advertised = {
            device_layout(device)
            for device in dra_util.get_amd_gpu_devices_from_slices(
                slices, node_name=node.host_name
            )
        } - {""}
        unsupported = sorted(advertised - supported)
        compared[node.host_name] = {
            "advertised": sorted(advertised),
            "unsupported": unsupported,
        }
        if unsupported and not target_node:
            target_node = node.host_name
            target_device = device_for_layout(node.host_name, unsupported[0])

    if not target_node:
        K8Helper.triage(
            environment,
            bool(compared),
            "No GPU node could be compared: no model on this cluster has partition "
            "profiles listed in amdgpu-features.json",
        )
        K8Helper.triage(
            environment,
            any(entry["advertised"] for entry in compared.values()),
            f"No comparable node advertises any layout, so nothing could be compared: "
            f"{compared}",
        )
        pytest.skip(
            f"Every advertised layout is one its model supports, so there is no "
            f"unsupported combination to claim: {compared}"
        )

    K8Helper.triage(
        environment,
        target_device is not None,
        f"Node {target_node} advertised {compared[target_node]['unsupported']} a "
        f"moment ago but no longer publishes a device for it",
    )
    layout = device_layout(target_device)
    target_pci = dra_util.get_device_pci_address(target_device)
    Logger.info(
        f"Node {target_node} advertises {layout} on GPU {target_pci}, which "
        f"amdgpu-features.json does not list for this model"
    )

    claim_name, pod_name = "unsupported-layout-claim", "unsupported-layout-pod"
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(
        namespace, pod_names=[pod_name], claim_names=[claim_name]
    )
    request.addfinalizer(
        lambda: dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment)
    )
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace, pod_names=[pod_name], claim_names=[claim_name]
        )
    )

    start_claimed_pod(
        namespace, environment, claim_name, pod_name,
        pinned_layout_selector(target_device), target_node,
    )

    decided, detail = scheduler_decision(pod_name, namespace)
    K8Helper.triage(
        environment,
        decided,
        f"The scheduler neither placed nor refused {pod_name} - {detail}",
    )

    allocated = read_claim_devices(claim_name, namespace, environment)
    # Without an allocation the Pod cannot be running
    running = False
    if allocated:
        running = not k8_util.k8_check_pod_running(
            namespace, [common.PodInfo(pod_name, 1, 1)], sleep_time=20, total_attempts=15
        )

    try:
        node_modes = dra_util.read_gpu_partition_modes(gpu_cluster, target_node)
    except RuntimeError as e:
        node_modes = {}
        Logger.warning(f"GPU state on {target_node} could not be read: {e}")
    real_layout = "_".join(node_modes.get(target_pci, ("", "")))

    outcome = (
        "allocated and the Pod ran"
        if running
        else "allocated, the Pod did not run"
        if allocated
        else "never allocated, the Pod stayed Pending"
    )
    Logger.info(
        f"Claiming unsupported {layout} on {target_node}: {outcome}; the GPU reports "
        f"'{real_layout}'; claim holds {sorted(allocated)}"
    )

    if not running:
        ret_code, pods = k8_util.k8_get_pods(namespace, pod_name_pattern=pod_name)
        phase = pods[0].get("status", {}).get("phase") if ret_code == 0 and pods else "?"
        ret_code, events, _ = k8_util.k8_get_events(namespace, pod_name=pod_name)
        warnings = (
            [event.message or "" for event in events.items if event.type == "Warning"]
            if ret_code == 0
            else []
        )
        on_node = dra_util.get_live_dra_driver_pods(namespace, node_name=target_node)
        reported, detail = (None, f"no plugin Pod on {target_node}")
        if on_node:
            plugin_pod = on_node[0]["metadata"]["name"]
            ret_code, plugin_logs, _ = k8_util.k8_get_pod_logs(
                plugin_pod, namespace, since="24h"
            )
            reported = layout in plugin_logs if ret_code == 0 else None
            detail = plugin_pod
        Logger.info(
            f"{pod_name} is {phase}, warnings {warnings}. Plugin Pod {detail} "
            f"mentions {layout} in its log: {reported}"
        )

    if running:
        K8Helper.triage(
            environment,
            target_pci in node_modes,
            f"GPU {target_pci} is not among the GPUs {target_node} reports "
            f"({sorted(node_modes)}), so whether {pod_name} runs on a GPU in "
            f"{layout} cannot be told",
        )
        K8Helper.triage(
            environment,
            real_layout == layout,
            f"{pod_name} is Running on GPU {target_pci} after claiming {layout}, but "
            f"the GPU reports '{real_layout}'. The workload believes it has a layout "
            f"the hardware was never put into",
        )

    Logger.info(f"✓ Unsupported {layout} on {target_node} was not silently served")


def check_layout_reuse_without_reload(environment, request, gpu_cluster, namespace) -> None:
    """Check that a claim for a layout the node already holds does not reload the driver.

    Args:
        environment: Test environment
        request: Pytest request, used to register the cleanup
        gpu_cluster: Cluster object whose cluster_nodes are inspected
        namespace: Namespace the claims and Pods are created in
    """

    # A layout outside the default nps1
    target_node, layout = gpu_node_supporting(
        gpu_cluster,
        cpx_outside_nps1,
    )
    if not target_node:
        pytest.skip(
            "No node supports a cpx layout outside nps1; from the default nps1 a claim "
            "never changes the memory mode, so no reload would be expected anyway"
        )

    device = device_for_layout(target_node, layout)
    K8Helper.triage(
        environment, device is not None, f"No {layout} device on {target_node}"
    )
    selector = pinned_layout_selector(device)
    target_pci = dra_util.get_device_pci_address(device)

    claims = ["reuse-first-claim", "reuse-second-claim", "reuse-fresh-claim"]
    pods = ["reuse-first-pod", "reuse-second-pod", "reuse-fresh-pod"]
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(namespace, pod_names=pods, claim_names=claims)
    request.addfinalizer(
        lambda: dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment)
    )
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace, pod_names=pods, claim_names=claims
        )
    )

    # The first claim must change the memory mode, so start from SPX/NPS1
    dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment)

    def start(index):
        start_claimed_pod(
            namespace, environment, claims[index], pods[index], selector, target_node,
        )

    # Change times of the amdgpu module and its initstate, which advance on each load
    def reload_token():
        paths = ["/sys/module/amdgpu", "/sys/module/amdgpu/initstate"]
        result = k8_util.run_command_on_node(
            gpu_cluster, target_node, ["stat", "-c", "%n %Z", *paths]
        )
        times = dict(
            re.findall(r"^(\S+) (\d+)\s*$", (result[1] if result else "") or "", re.MULTILINE)
        )
        K8Helper.triage(
            environment,
            bool(result) and result[0] == 0 and all(path in times for path in paths),
            f"The amdgpu load time on {target_node} could not be read: {result}",
        )
        return tuple(int(times[path]) for path in paths)

    # The first claim changes the node's memory mode
    token_before = reload_token()
    start(0)
    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(pods[0], 1, 1)], sleep_time=20, total_attempts=45
    )
    token_after = reload_token()
    K8Helper.triage(
        environment,
        all(after > before for after, before in zip(token_after, token_before)),
        f"The amdgpu load time on {target_node} went from {token_before} to "
        f"{token_after} for the first {layout} claim, which changes the node's memory "
        f"mode, so the driver should have reloaded",
    )
    node_modes = dra_util.read_gpu_partition_modes(gpu_cluster, target_node)
    K8Helper.triage(
        environment,
        target_pci in node_modes and "_".join(node_modes[target_pci]) == layout,
        f"GPU {target_pci} is in '{'_'.join(node_modes.get(target_pci, ('', '')))}' "
        f"after the first {layout} claim, expected {layout}",
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"The first {layout} Pod did not run on {target_node} - {failed_pods}",
    )

    # Scenario 1: a second claim for the layout the node is already in
    token_before = reload_token()
    start(1)
    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(pods[1], 1, 1)]
    )
    token_after = reload_token()
    K8Helper.triage(
        environment,
        token_after == token_before,
        f"The amdgpu load time on {target_node} went from {token_before} to "
        f"{token_after}. A second {layout} claim on a node already in {layout} should "
        f"not reload the driver",
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"A second {layout} claim on an already-{layout} node did not run - {failed_pods}",
    )
    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(pods[0], 1, 1)]
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"The first {layout} Pod was disturbed by the second claim - {failed_pods}",
    )

    # Scenario 2: every Pod gone, then a fresh claim for the same layout
    Logger.info(f"Removing both {layout} Pods, leaving {target_node} idle")
    dra_util.cleanup_pods_and_claims(
        namespace, pod_names=pods[:2], claim_names=claims[:2]
    )
    node_modes = dra_util.read_gpu_partition_modes(gpu_cluster, target_node)
    K8Helper.triage(
        environment,
        target_pci in node_modes
        and "_".join(node_modes[target_pci]) == layout,
        f"GPU {target_pci} is in '{'_'.join(node_modes.get(target_pci, ('', '')))}' "
        f"after its Pods were removed, expected it left in {layout}",
    )

    token_before = reload_token()
    start(2)
    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(pods[2], 1, 1)]
    )
    token_after = reload_token()
    K8Helper.triage(
        environment,
        token_after == token_before,
        f"The amdgpu load time on {target_node} went from {token_before} to "
        f"{token_after}. A fresh {layout} claim on a node already left in {layout} "
        f"should not reload the driver",
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"A fresh {layout} claim on an idle node already in {layout} did not run - "
        f"{failed_pods}",
    )

    Logger.info(f"✓ {target_node} reused {layout} twice without a reload")


def check_memory_mode_taints(environment, request, gpu_cluster, namespace) -> None:
    """Check that a claim's memory mode taints every device on the node needing another.

    Once the claim is released the taints clear, and a claim for a blocked layout is granted.

    Args:
        environment: Test environment
        request: Pytest request, used to register the cleanup
        gpu_cluster: Cluster object whose cluster_nodes are inspected
        namespace: Namespace the claims and Pods are created in
    """

    target_node, held_layout = gpu_node_supporting(
        gpu_cluster,
        lambda profiles: cpx_outside_nps1(profiles)
        if any(p.endswith("_NPS1") for p in profiles)
        else "",
    )
    if not target_node:
        pytest.skip(
            "No node supports a cpx layout in a memory mode other than nps1, so there "
            "is no second mode for a taint to block"
        )
    held_memory = held_layout.split("_")[1]

    device = device_for_layout(target_node, held_layout)
    K8Helper.triage(
        environment, device is not None, f"No {held_layout} device on {target_node}"
    )

    claim_name, pod_name = "memory-mode-claim", "memory-mode-pod"
    blocked_claim, blocked_pod = "memory-mode-blocked-claim", "memory-mode-blocked-pod"
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(
        namespace,
        pod_names=[pod_name, blocked_pod],
        claim_names=[claim_name, blocked_claim],
    )
    request.addfinalizer(
        lambda: dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment)
    )
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace,
            pod_names=[pod_name, blocked_pod],
            claim_names=[claim_name, blocked_claim],
        )
    )

    Logger.info(f"Putting {target_node} into {held_memory} with a {held_layout} claim")
    start_claimed_pod(
        namespace, environment, claim_name, pod_name,
        pinned_layout_selector(device), target_node,
    )
    # A memory-mode change reloads amdgpu
    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(pod_name, 1, 1)], sleep_time=20, total_attempts=45
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{held_layout} Pod did not run on {target_node}; a memory-mode change "
        f"reloads amdgpu and may have failed - {failed_pods}",
    )

    def taints_settled():
        wrong_mode, same_mode = [], []
        for entry in dra_util.list_device_taints(node_name=target_node, strict=True):
            layout = device_layout({"name": entry["device"]})
            if not layout:
                continue
            conflict = any(
                taint.get("key") == "gpu.amd.com/memory-partition-conflict"
                and taint.get("effect") == "NoExecute"
                for taint in entry["taints"]
            )
            target = wrong_mode if not layout.endswith(f"_{held_memory}") else same_mode
            target.append((entry["device"], conflict))
        settled = (
            bool(wrong_mode)
            and all(tainted for _, tainted in wrong_mode)
            and not any(tainted for _, tainted in same_mode)
        )
        return settled, (
            f"other memory modes tainted: {sorted(wrong_mode)}; "
            f"{held_memory} devices tainted: {sorted(t for t in same_mode if t[1])}"
        )

    settled, detail = dra_util.wait_until(
        taints_settled, f"memory-mode taints on {target_node}"
    )
    K8Helper.triage(
        environment,
        settled,
        f"With {target_node} in {held_memory}, every device needing another memory "
        f"mode should be tainted and no {held_memory} device should be - {detail}",
    )

    blocked_layouts = sorted(
        {
            layout
            for entry in dra_util.list_device_taints(node_name=target_node, strict=True)
            for layout in [device_layout({"name": entry["device"]})]
            if layout and not layout.endswith(f"_{held_memory}")
        }
    )
    K8Helper.triage(
        environment,
        bool(blocked_layouts),
        f"No device on {target_node} needs a memory mode other than {held_memory}, "
        f"so there is nothing for the taint to block",
    )
    blocked_layout = blocked_layouts[0]
    blocked_device = device_for_layout(target_node, blocked_layout)
    K8Helper.triage(
        environment,
        blocked_device is not None,
        f"Node {target_node} no longer advertises a {blocked_layout} device",
    )

    start_claimed_pod(
        namespace, environment, blocked_claim, blocked_pod,
        pinned_layout_selector(blocked_device), target_node,
    )
    decided, detail = scheduler_decision(blocked_pod, namespace)
    K8Helper.triage(
        environment,
        decided,
        f"The scheduler neither placed nor refused {blocked_pod} - {detail}",
    )
    blocked_devices = read_claim_devices(blocked_claim, namespace, environment)
    K8Helper.triage(
        environment,
        not blocked_devices,
        f"A {blocked_layout} claim was given {sorted(blocked_devices)} while "
        f"{target_node} is in {held_memory}",
    )

    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(pod_name, 1, 1)]
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{pod_name} was disturbed by the blocked {blocked_layout} claim - {failed_pods}",
    )

    Logger.info(f"Releasing every claim on {target_node} and waiting for the taints to clear")
    dra_util.cleanup_pods_and_claims(
        namespace,
        pod_names=[pod_name, blocked_pod],
        claim_names=[claim_name, blocked_claim],
    )
    cleared, detail = dra_util.wait_for_device_taints_cleared(target_node)
    K8Helper.triage(
        environment,
        cleared,
        f"Device taints on {target_node} did not clear after the last claim was "
        f"released - {detail}",
    )

    # The node is idle and its taints are gone: the mode that was blocked can now be taken.
    # This changes the memory mode again, which reloads amdgpu
    Logger.info(f"Retrying the {blocked_layout} claim on the idle {target_node}")
    start_claimed_pod(
        namespace, environment, blocked_claim, blocked_pod,
        pinned_layout_selector(blocked_device), target_node,
    )
    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(blocked_pod, 1, 1)], sleep_time=20, total_attempts=45
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{blocked_layout} Pod did not run on {target_node} after {held_memory} was released; "
        f"the taints cleared but the node did not take the other memory mode - {failed_pods}",
    )
    granted = read_claim_devices(blocked_claim, namespace, environment)
    K8Helper.triage(
        environment,
        granted == {blocked_device["name"]},
        f"The retried {blocked_layout} claim was given {sorted(granted)}, "
        f"expected {blocked_device['name']}",
    )

    Logger.info(
        f"✓ {held_memory} blocked other memory modes on {target_node}, then cleared, "
        f"and {blocked_layout} was granted"
    )


def check_spx_device_class(environment, request, gpu_cluster, namespace, dra_api_version) -> None:
    """Check that the spx DeviceClass carries the extended resource name with the gate on.

    Args:
        environment: Test environment
        request: Pytest request, used to register the cleanup
        gpu_cluster: Cluster object whose cluster_nodes are inspected
        namespace: Namespace the claims and Pods are created in
        dra_api_version: DRA API version in use
    """
    spx_class_name = f"{dra_util.DEVICE_CLASS_NAME}-spx"

    # Both DeviceClasses are updated separately
    def extended_name_moved_to_spx():
        names = extended_resource_names(dra_api_version, spx_class_name)
        return (
            names[spx_class_name] == DEFAULT_EXTENDED_RESOURCE
            and not names[dra_util.DEVICE_CLASS_NAME]
        ), f"{names}"

    moved, detail = dra_util.wait_until(
        extended_name_moved_to_spx,
        f"{DEFAULT_EXTENDED_RESOURCE} moved to {spx_class_name}",
    )
    K8Helper.triage(
        environment,
        moved,
        f"With AutoPartition on, extendedResourceName is {detail}; expected "
        f"{spx_class_name} to carry '{DEFAULT_EXTENDED_RESOURCE}' and "
        f"{dra_util.DEVICE_CLASS_NAME} to carry none, otherwise an "
        f"{DEFAULT_EXTENDED_RESOURCE} request could be given a partition",
    )

    target_node, _ = gpu_node_supporting(gpu_cluster, bool)
    K8Helper.triage(environment, bool(target_node), "No partition-capable GPU node found")

    pod_name = "spx-class-request-pod"
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(namespace, pod_names=[pod_name])
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(namespace, pod_names=[pod_name])
    )
    ret_code, _, ret_stderr = dra_util.create_pod_with_extended_resource(
        pod_name,
        namespace,
        DEFAULT_EXTENDED_RESOURCE,
        image=dra_util.TEST_POD_IMAGE,
        node_selector={"kubernetes.io/hostname": target_node},
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to create {pod_name}: {ret_stderr}"
    )
    failed_pods = k8_util.k8_check_pod_running(namespace, [common.PodInfo(pod_name, 1, 1)])
    K8Helper.triage(
        environment,
        not failed_pods,
        f"Pod asking for {DEFAULT_EXTENDED_RESOURCE} did not reach Running with "
        f"AutoPartition on - {failed_pods}",
    )

    claims = dra_util.list_resource_claims_owned_by_pod(namespace, pod_name, strict=True)
    K8Helper.triage(
        environment,
        len(claims) == 1,
        f"Pod asking for {DEFAULT_EXTENDED_RESOURCE} has {len(claims)} generated "
        f"ResourceClaim(s), expected 1",
    )
    named_classes = {
        request_spec.get("exactly", request_spec).get("deviceClassName")
        for request_spec in claims[0].get("spec", {}).get("devices", {}).get("requests", [])
    }
    K8Helper.triage(
        environment,
        named_classes == {spx_class_name},
        f"The claim generated for {DEFAULT_EXTENDED_RESOURCE} names DeviceClass "
        f"{sorted(named_classes)}, expected {spx_class_name}",
    )

    allocated = dra_util.get_allocated_devices(claims[0])
    K8Helper.triage(
        environment,
        len(allocated) == 1,
        f"The claim generated for {DEFAULT_EXTENDED_RESOURCE} holds "
        f"{sorted(allocated)}, expected one device",
    )
    device_name = next(iter(allocated))
    modes = {
        device.get("name"): (
            device.get("attributes", {}).get("computePartition") or ""
        ).upper()
        for device in dra_util.get_amd_gpu_devices_from_slices(node_name=target_node)
    }
    K8Helper.triage(
        environment,
        modes.get(device_name) == "SPX",
        f"Pod asking for {DEFAULT_EXTENDED_RESOURCE} was given {device_name}, whose "
        f"computePartition is '{modes.get(device_name)}', expected a whole GPU in SPX",
    )

    Logger.info(
        f"✓ {DEFAULT_EXTENDED_RESOURCE} served from {spx_class_name} as {device_name}"
    )


def check_whole_gpu_request_refused(environment, request, gpu_cluster, namespace, dra_api_version) -> None:
    """Check that an amd.com/gpu request is refused rather than given a partition.

    Args:
        environment: Test environment
        request: Pytest request, used to register the cleanup
        gpu_cluster: Cluster object whose cluster_nodes are inspected
        namespace: Namespace the claims and Pods are created in
        dra_api_version: DRA API version in use
    """

    target_node, cpx_layout = gpu_node_supporting(
        gpu_cluster,
        lambda profiles: next(
            iter(sorted(p for p in profiles if p.startswith("CPX"))), ""
        ),
    )
    if not target_node:
        pytest.skip("No node on this cluster supports a cpx layout")

    # Read before the node is filled, so a missing mapping fails without repartitioning
    spx_class_name = f"{dra_util.DEVICE_CLASS_NAME}-spx"

    def spx_class_mapped():
        names = extended_resource_names(dra_api_version, spx_class_name)
        return names[spx_class_name] == DEFAULT_EXTENDED_RESOURCE, f"{names}"

    mapped, detail = dra_util.wait_until(
        spx_class_mapped, f"{DEFAULT_EXTENDED_RESOURCE} mapped onto {spx_class_name}"
    )
    K8Helper.triage(
        environment,
        mapped,
        f"{spx_class_name} does not carry extendedResourceName "
        f"{DEFAULT_EXTENDED_RESOURCE} ({detail}), so an unscheduled Pod would not show "
        f"that a partition was refused",
    )

    cpx_by_gpu = {}
    for device in dra_util.get_amd_gpu_devices_from_slices(node_name=target_node):
        if device_layout(device) == cpx_layout:
            cpx_by_gpu.setdefault(dra_util.get_device_pci_address(device), device)
    K8Helper.triage(
        environment,
        bool(cpx_by_gpu),
        f"Node {target_node} advertises no {cpx_layout} device to claim",
    )

    claim_names = [f"busy-gpu-claim-{index}" for index in range(len(cpx_by_gpu))]
    pod_names = [f"busy-gpu-pod-{index}" for index in range(len(cpx_by_gpu))]
    spx_pod_name = "whole-gpu-request-pod"

    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(
        namespace, pod_names=pod_names + [spx_pod_name], claim_names=claim_names
    )
    request.addfinalizer(
        lambda: dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment)
    )
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace, pod_names=pod_names + [spx_pod_name], claim_names=claim_names
        )
    )

    Logger.info(f"Putting all {len(cpx_by_gpu)} GPU(s) on {target_node} into {cpx_layout}")
    for index, device in enumerate(cpx_by_gpu.values()):
        start_claimed_pod(
            namespace, environment, claim_names[index], pod_names[index],
            pinned_layout_selector(device), target_node,
        )

    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(name, 1, 1) for name in pod_names]
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"The {cpx_layout} Pods that make every GPU busy did not all run - {failed_pods}",
    )

    node_modes = dra_util.read_gpu_partition_modes(gpu_cluster, target_node)
    gpus_not_in_layout = sorted(
        pci
        for pci, (compute, memory) in node_modes.items()
        if f"{compute}_{memory}".upper() != cpx_layout
    )
    every_gpu_partitioned = not gpus_not_in_layout
    K8Helper.triage(
        environment,
        every_gpu_partitioned,
        f"GPU(s) {gpus_not_in_layout} on {target_node} are not in {cpx_layout}, so a "
        f"whole GPU is still available and a refusal would prove nothing",
    )

    ret_code, _, ret_stderr = dra_util.create_pod_with_extended_resource(
        spx_pod_name,
        namespace,
        DEFAULT_EXTENDED_RESOURCE,
        image=dra_util.TEST_POD_IMAGE,
        node_selector={"kubernetes.io/hostname": target_node},
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to create {spx_pod_name}: {ret_stderr}"
    )

    decided, detail = scheduler_decision(spx_pod_name, namespace)
    K8Helper.triage(
        environment,
        decided,
        f"The scheduler neither placed nor refused {spx_pod_name} - {detail}",
    )

    ret_code, pods = k8_util.k8_get_pods(namespace, pod_name_pattern=spx_pod_name)
    K8Helper.triage(
        environment, ret_code == 0 and bool(pods), f"Failed to get pod {spx_pod_name}"
    )
    pod_phase = pods[0].get("status", {}).get("phase", "Unknown")
    K8Helper.triage(
        environment,
        pod_phase != "Running",
        f"{spx_pod_name} asking for {DEFAULT_EXTENDED_RESOURCE} is {pod_phase} while "
        f"every GPU on {target_node} is in {cpx_layout}, so it was served a partition",
    )

    # A refused Pod has no generated claim; any that exists must name -spx and hold nothing
    generated = dra_util.list_resource_claims_owned_by_pod(
        namespace, spx_pod_name, strict=True
    )
    Logger.info(
        f"{spx_pod_name} is {pod_phase} with {len(generated)} generated ResourceClaim(s)"
    )
    for claim in generated:
        named_classes = {
            request_spec.get("exactly", request_spec).get("deviceClassName")
            for request_spec in claim.get("spec", {}).get("devices", {}).get("requests", [])
        }
        K8Helper.triage(
            environment,
            named_classes == {spx_class_name},
            f"The claim generated for {DEFAULT_EXTENDED_RESOURCE} names DeviceClass "
            f"{sorted(named_classes)}, expected {spx_class_name}",
        )
        served = dra_util.get_allocated_devices(claim)
        K8Helper.triage(
            environment,
            not served,
            f"The claim generated for {DEFAULT_EXTENDED_RESOURCE} holds {sorted(served)} "
            f"while every GPU on {target_node} is partitioned",
        )

    Logger.info(
        f"✓ {DEFAULT_EXTENDED_RESOURCE} was refused on {target_node} rather than "
        f"given a {cpx_layout} partition"
    )


def check_gate_off_extended_resource(
    environment, request, gpu_cluster, namespace, dra_api_version, set_gate,
    skip_without_extended_resource=None, recreate_device_class=False,
) -> None:
    """Check that a node still serves a whole GPU through amd.com/gpu with AutoPartition off

    After the gate is turned off by an in-place upgrade, an amd.com/gpu Pod can stay Pending
    with "Insufficient amd.com/gpu" although the DeviceClass already carries the name; this
    is an xfail unless recreate_device_class is set, which recreates the DeviceClass first and
    then expects the Pod to run.

    Args:
        environment: Test environment
        request: Pytest request, used to register the cleanup
        gpu_cluster: Cluster object whose cluster_nodes are inspected
        namespace: Namespace the claims and Pods are created in
        dra_api_version: DRA API version in use
        set_gate: Turns the AutoPartition gate on (True) or off (False), returning whether
            it took; how the gate is set differs between the Helm chart and the operator
        skip_without_extended_resource: Called once the whole-GPU checks have passed, to skip
            a release that cannot map amd.com/gpu onto the DeviceClasses
        recreate_device_class: Delete and recreate the gpu.amd.com DeviceClass, unchanged, before
            the Pod is created
    """
    target_node, _ = gpu_node_supporting(gpu_cluster, bool)
    K8Helper.triage(environment, bool(target_node), "No partition-capable GPU node found")

    partitioned = {
        pci: (compute, memory)
        for pci, (compute, memory) in dra_util.read_gpu_partition_modes(
            gpu_cluster, target_node
        ).items()
        if compute and compute != "SPX"
    }
    if partitioned:
        pytest.skip(
            f"Node {target_node} has GPUs in a non-SPX layout {partitioned}; the "
            f"case covers a node whose GPUs are whole"
        )

    # Every GPU node runs the plugin, so clearing the gate restarts it on all of them,
    # not only the node being read
    gpu_nodes = [
        node.host_name for node in gpu_cluster.cluster_nodes if node.is_gpu_node()
    ]
    held = {
        node: claims
        for node, claims in dra_util.nodes_holding_allocated_claims().items()
        if node in gpu_nodes
    }
    K8Helper.triage(
        environment,
        not held,
        f"Claim(s) {held} are allocated on GPU node(s); the gate must not change "
        f"underneath a live allocation",
    )

    def restore_module_state():
        Logger.info("Finalizer: turning AutoPartition back on")
        set_gate(True)
        restored, detail = dra_util.wait_until(
            lambda: (
                any(len(items) > 1 for items in devices_by_gpu(target_node).values()),
                f"devices per GPU: {({k: len(v) for k, v in devices_by_gpu(target_node).items()})}",
            ),
            f"AutoPartition layout republished on {target_node}",
            timeout=dra_util.WAIT_TIMEOUT_SECONDS,
        )
        if not restored:
            Logger.error(
                f"AutoPartition devices did not come back on {target_node}, so later "
                f"cases will start against an unsettled driver - {detail}"
            )

    request.addfinalizer(restore_module_state)

    # No cordon: on a KMM-managed node it makes KMM unload amdgpu, so no device is published again
    Logger.info("Turning AutoPartition off")
    K8Helper.triage(
        environment, set_gate(False), "AutoPartition could not be turned off"
    )

    def whole_gpus_published():
        by_gpu = devices_by_gpu(target_node)
        if not by_gpu:
            return False, "no devices published yet"
        sharing = {pci: len(items) for pci, items in by_gpu.items() if len(items) != 1}
        return not sharing, f"GPUs advertising more than one device: {sharing}"

    whole, detail = dra_util.wait_until(
        whole_gpus_published,
        f"whole GPUs published on {target_node}",
        timeout=dra_util.WAIT_TIMEOUT_SECONDS,
    )
    K8Helper.triage(
        environment,
        whole,
        f"With AutoPartition off, {target_node} did not go back to one device per "
        f"GPU - {detail}",
    )

    # The whole-GPU checks above have passed; the rest needs amd.com/gpu served by DRA
    if skip_without_extended_resource:
        skip_without_extended_resource()

    spx_class_name = f"{dra_util.DEVICE_CLASS_NAME}-spx"

    def extended_name_back_on_default():
        names = extended_resource_names(dra_api_version, spx_class_name)
        spx_exists, _, _ = dra_util.verify_device_class_exists(
            dra_api_version, spx_class_name
        )
        return (
            names[dra_util.DEVICE_CLASS_NAME] == DEFAULT_EXTENDED_RESOURCE
            and not spx_exists
        ), f"{names}, {spx_class_name} exists={spx_exists}"

    restored, detail = dra_util.wait_until(
        extended_name_back_on_default,
        f"{DEFAULT_EXTENDED_RESOURCE} back on {dra_util.DEVICE_CLASS_NAME}",
        timeout=dra_util.WAIT_TIMEOUT_SECONDS,
    )
    K8Helper.triage(
        environment,
        restored,
        f"With AutoPartition off, extendedResourceName is {detail}; expected "
        f"{dra_util.DEVICE_CLASS_NAME} to carry '{DEFAULT_EXTENDED_RESOURCE}' and "
        f"{spx_class_name} to be gone",
    )

    if recreate_device_class:
        _, _, device_class = dra_util.verify_device_class_exists(
            dra_api_version, dra_util.DEVICE_CLASS_NAME
        )
        K8Helper.triage(
            environment,
            device_class is not None,
            f"DeviceClass {dra_util.DEVICE_CLASS_NAME} not found, so it cannot be recreated",
        )
        # Keeps the labels and annotations, so the Helm release still owns the class
        body = {
            "apiVersion": f"{dra_util.DRA_API_GROUP}/{dra_api_version}",
            "kind": "DeviceClass",
            "metadata": {
                key: value
                for key, value in device_class["metadata"].items()
                if key in ("name", "labels", "annotations")
            },
            "spec": device_class["spec"],
        }
        ret_code, _, ret_stderr = k8_util.k8_delete_custom_resource(
            dra_util.DRA_API_GROUP, dra_api_version, "deviceclasses", "",
            dra_util.DEVICE_CLASS_NAME,
        )
        K8Helper.triage(
            environment,
            ret_code == 0,
            f"Failed to delete DeviceClass {dra_util.DEVICE_CLASS_NAME}: {ret_stderr}",
        )
        still_there, _, _ = dra_util.verify_device_class_exists(
            dra_api_version, dra_util.DEVICE_CLASS_NAME
        )
        K8Helper.triage(
            environment,
            not still_there,
            f"DeviceClass {dra_util.DEVICE_CLASS_NAME} still exists after it was deleted",
        )
        ret_code, _, ret_stderr = k8_util.k8_create_custom_resource(body)
        K8Helper.triage(
            environment,
            ret_code == 0,
            f"Failed to recreate DeviceClass {dra_util.DEVICE_CLASS_NAME}: {ret_stderr}",
        )

    pod_name = "gate-off-whole-gpu-pod"
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(namespace, pod_names=[pod_name])
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(namespace, pod_names=[pod_name])
    )
    ret_code, _, ret_stderr = dra_util.create_pod_with_extended_resource(
        pod_name,
        namespace,
        DEFAULT_EXTENDED_RESOURCE,
        image=dra_util.TEST_POD_IMAGE,
        node_selector={"kubernetes.io/hostname": target_node},
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to create {pod_name}: {ret_stderr}"
    )
    failed_pods = k8_util.k8_check_pod_running(namespace, [common.PodInfo(pod_name, 1, 1)])
    K8Helper.triage(
        environment,
        not failed_pods,
        f"amd.com/gpu Pod did not reach Running on {target_node} with AutoPartition "
        f"off - {failed_pods}",
        expected_to_fail=not recreate_device_class,
    )

    gpu_count = dra_util.get_pod_gpu_count(pod_name, namespace)
    K8Helper.triage(
        environment,
        gpu_count == 1,
        f"amd.com/gpu Pod on {target_node} sees {gpu_count} GPU device(s), expected 1",
    )

    ret_code, node_pods = k8_util.k8_get_pods(namespace, node_name=target_node)
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to read Pods on {target_node}"
    )
    failed_phase_pods = [
        pod["metadata"]["name"]
        for pod in node_pods or []
        if pod.get("status", {}).get("phase") == "Failed"
    ]
    K8Helper.triage(
        environment,
        not failed_phase_pods,
        f"Pod(s) {sorted(failed_phase_pods)} on {target_node} are Failed after turning "
        f"AutoPartition off",
    )

    Logger.info(f"✓ {target_node} served a whole GPU with AutoPartition turned off")
