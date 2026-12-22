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
AutoPartition tests, driven by the DRA driver's AutoPartition feature gate.

The gate is on for every test in this module, applied by the install fixture rather
than by a test, so the gate is a precondition here and not the subject.

This module must never run on a node where Device Config Manager is deployed: both
change the GPU partition layout and would fight over it. test_dra_partitioning.py
drives Device Config Manager and must stay on separate nodes.
"""

import types
import logging
import pytest
import lib.amdgpu as amdgpu_util
import lib.common as common
import lib.k8_util as k8_util
import lib.dra_util as dra_util
import lib.dra_autopartition_util as autopartition_util
from lib.util import K8Helper

Logger = logging.getLogger("k8.dra-driver.test_dra_autopartition")

pytestmark = pytest.mark.dra_gate("AutoPartition")

# Extended resource the chart maps by default
DEFAULT_EXTENDED_RESOURCE = autopartition_util.DEFAULT_EXTENDED_RESOURCE

# Chart value that turns the AutoPartition gate on
GATE_VALUE_KEY = "featureGates.AutoPartition"


def pytest_generate_tests(metafunc):
    """Parametrize the repartition test with the cpx and dpx layouts this model supports"""
    autopartition_util.parametrize_repartition_layouts(metafunc)


@pytest.fixture(autouse=True, scope="module")
def skip_module(gpu_cluster, environment):
    """Skip the module unless this cluster can run AutoPartition at all.

    Module scope matters: it runs before the install fixture, so a cluster that cannot
    partition never has the gate turned on and the driver restarted for nothing.
    """
    if environment.deployment_mode != "k8":
        pytest.skip(
            f"Skipping AutoPartition testcases for {environment.deployment_mode} deployment"
        )

    dra_available, error_msg, _ = dra_util.check_dra_api_available()
    if not dra_available:
        pytest.skip(f"DRA API not available: {error_msg}")

    autopartition_util.skip_if_device_config_manager_deployed(environment)

    series = {
        node.gpu_series for node in gpu_cluster.cluster_nodes if node.is_gpu_node()
    }
    if not any(
        amdgpu_util.get_gpu_features_by_series(name).get("partition_profiles", [])
        for name in series
    ):
        pytest.skip(f"No GPU series on this cluster can be partitioned: {sorted(series)}")

    return


@pytest.fixture(scope="module")
def autopartition_install(
    request,
    gpu_cluster,
    images,
    dra_driver_install,
    dra_driver_release_name,
    dra_driver_namespace,
    environment,
    dra_driver_base_values,
):
    """Upgrade the installed DRA driver with the AutoPartition gate on.

    Module scope: the gate is a precondition for every case here, so it is applied once
    rather than per case, each of which would cost a rollout. Partition state is reset
    and the chart defaults restored on teardown, including when setup fails partway.

    The returned set_gate applies a different gate value mid-module and is how the
    gate-off case turns it off again.
    """
    node_names = [
        node.host_name for node in gpu_cluster.cluster_nodes if node.is_gpu_node()
    ]

    def set_gate(values):
        """Upgrade the release with these Helm values and wait for the rollout.

        Base values (e.g. kubeletPlugin.kmmDriverEnabled in deviceconfig mode) are
        always merged in so they survive --reset-values upgrades.
        """
        merged = {**dra_driver_base_values, **values}
        applied, detail = dra_util.upgrade_dra_driver_release(
            gpu_cluster, environment, images, dra_driver_release_name, dra_driver_namespace, merged
        )
        if not applied:
            Logger.error(f"Failed to set {values or 'the chart defaults'}: {detail}")
        return applied, detail

    # Registered before the gate is applied, so a failed upgrade still restores the chart
    request.addfinalizer(lambda: set_gate({}))

    applied, detail = set_gate({GATE_VALUE_KEY: "true"})
    K8Helper.triage(
        environment, applied, f"DRA driver not ready with AutoPartition on: {detail}"
    )

    # Runs before the chart is restored, while the gate is still on
    request.addfinalizer(
        lambda: dra_util.reset_auto_partition_state(gpu_cluster, dra_driver_namespace, environment)
    )

    def devices_published():
        missing = [
            name
            for name in node_names
            if not dra_util.get_amd_gpu_devices_from_slices(node_name=name)
        ]
        return not missing, f"no devices published on: {missing}"

    published, detail = dra_util.wait_until(
        devices_published, "AutoPartition devices published on every GPU node"
    )
    K8Helper.triage(environment, published, f"After enabling AutoPartition, {detail}")

    # Whole GPUs are published with the gate off too, so a chart that ignored the value
    # would pass the wait above
    enabled, detail = dra_util.wait_until(
        lambda: (
            dra_util.is_auto_partition_enabled(),
            "no published device carries computePartition",
        ),
        "AutoPartition devices carry computePartition",
    )
    K8Helper.triage(
        environment, enabled, f"AutoPartition is not in effect after the upgrade: {detail}"
    )

    # Put right any layout a run killed before its finalizers left behind
    dra_util.reset_auto_partition_state(gpu_cluster, dra_driver_namespace, environment)

    return types.SimpleNamespace(set_gate=set_gate)


@pytest.fixture(autouse=True)
def start_state(autopartition_install, gpu_cluster, environment):
    """Fail a test before it runs when an earlier test or run left the cluster in a state
    it cannot start from"""
    autopartition_util.check_start_state(environment, gpu_cluster)


def test_dra_autopartition_advertises_partition_devices(
    autopartition_install, gpu_cluster, environment, images
):
    """Test that the AutoPartition gate advertises the layouts each GPU's model supports.

    A partition-capable GPU is advertised once per compute-and-memory combination, instead
    of once as a whole GPU. The expected set is the model's partition_profiles in
    amdgpu-features.json.

    Validates:
        - A partition-capable GPU advertises exactly the layouts its model supports; any
          missing or unexpected layout is named
        - A GPU that cannot be partitioned advertises exactly one device
        - Each device carries the attributes an AutoPartition device must publish
        - Every device's capacity value is the GPU's total, and its requestPolicy.default is
          the share of one partition
        - The node publishes one gpu-<index>-mutex counter set per GPU

    Fixtures:
        autopartition_install: DRA driver installed with the AutoPartition gate on
        gpu_cluster: Testbed node list, the source of each node's GPU model

    kubectl equivalents:
        kubectl get resourceslices -o yaml

    Expected outcome:
        Every partition-capable GPU is advertised as the layouts it allows, with full attributes
    """
    autopartition_util.check_advertises_partition_devices(environment, gpu_cluster, images)


def test_dra_autopartition_gate_off(
    request, autopartition_install, gpu_cluster, dra_driver_namespace, environment,
    dra_api_version
):
    """Test that turning AutoPartition off leaves a node with whole GPUs working.

    Turning the gate off reloads the driver, which republishes whatever state it
    finds. A node left in a partitioned layout is skipped: what the slice publishes for it
    is an open question, so no test covers it yet. The gate is a chart value, so the
    upgrade restarts the plugin on every GPU node, not only the node being read.

    Validates:
        - No claim in the cluster is allocated on any GPU node when the gate changes
        - The node advertises one device per GPU again
        - extendedResourceName is back on gpu.amd.com and gpu.amd.com-spx is gone
        - An amd.com/gpu request is served, and the Pod sees one GPU
        - No Pod on the node is left Failed

    Fixtures:
        autopartition_install: Applies the gate, and set_gate turns it off again here
        gpu_cluster: Testbed node list, used to find the GPU nodes
        dra_driver_namespace: Namespace the driver and the test Pod run in
        dra_api_version: DRA API version, for reading the DeviceClasses

    kubectl equivalents:
        kubectl get resourceslices -o yaml
        kubectl get deviceclass gpu.amd.com -o jsonpath='{.spec.extendedResourceName}'
        kubectl get pods -n <namespace> --field-selector spec.nodeName=<node>

    Expected outcome:
        The node serves whole GPUs through amd.com/gpu again, with no Pod left Failed. An
        amd.com/gpu Pod that stays Pending after the upgrade is an xfail, a possible Kubernetes
        bug that is not confirmed.
    """
    def set_gate(enabled):
        applied, _ = autopartition_install.set_gate({GATE_VALUE_KEY: "true"} if enabled else {})
        return applied

    autopartition_util.check_gate_off_extended_resource(
        environment, request, gpu_cluster, dra_driver_namespace, dra_api_version, set_gate
    )


def test_dra_autopartition_gate_off_recreate_class(
    request, autopartition_install, gpu_cluster, dra_driver_namespace, environment,
    dra_api_version
):
    """Test a node serves amd.com/gpu after the gate is turned off and the DeviceClass recreated.

    Same flow as test_dra_autopartition_gate_off, which is an xfail
    because the Pod stays Pending after the in-place upgrade. Here the gpu.amd.com
    DeviceClass is deleted and recreated unchanged once the gate is off, the recovery that
    made the Pod start.

    Validates:
        - Everything test_dra_autopartition_gate_off validates
        - With the DeviceClass recreated, the amd.com/gpu Pod reaches Running and sees one GPU

    Fixtures:
        autopartition_install: Applies the gate, and set_gate turns it off again here
        gpu_cluster: Testbed node list, used to find the GPU nodes
        dra_driver_namespace: Namespace the driver and the test Pod run in
        dra_api_version: DRA API version, for reading and recreating the DeviceClasses

    kubectl equivalents:
        kubectl get deviceclass gpu.amd.com -o yaml
        kubectl delete deviceclass gpu.amd.com

    Expected outcome:
        The node serves whole GPUs through amd.com/gpu again, with no Pod left Failed
    """
    def set_gate(enabled):
        applied, _ = autopartition_install.set_gate({GATE_VALUE_KEY: "true"} if enabled else {})
        return applied

    autopartition_util.check_gate_off_extended_resource(
        environment, request, gpu_cluster, dra_driver_namespace, dra_api_version, set_gate,
        recreate_device_class=True,
    )


def test_dra_autopartition_spx_device_class(
    request, autopartition_install, gpu_cluster, dra_driver_namespace, environment,
    dra_api_version
):
    """Test that the spx DeviceClass carries the extended resource name with the gate on.

    An amd.com/gpu request cannot constrain itself to whole GPUs, so with
    AutoPartition on the extended resource name moves to a second DeviceClass that
    offers only whole GPUs. Run with GPUs free, so a whole GPU is available to give.

    Validates:
        - gpu.amd.com-spx carries extendedResourceName and gpu.amd.com does not
        - The claim generated for the Pod names gpu.amd.com-spx
        - The device it is given is a whole GPU in SPX

    Fixtures:
        autopartition_install: DRA driver installed with the AutoPartition gate on
        gpu_cluster: Testbed node list, used to pin the Pod to a partition-capable node
        dra_driver_namespace: Namespace the test Pod runs in
        dra_api_version: DRA API version, for reading the DeviceClasses

    kubectl equivalents:
        kubectl get deviceclass -o yaml        # spec.extendedResourceName on each
        kubectl get resourceclaims -n <namespace> -o yaml

    Expected outcome:
        An amd.com/gpu Pod is served a whole SPX GPU through gpu.amd.com-spx
    """
    autopartition_util.check_spx_device_class(environment, request, gpu_cluster, dra_driver_namespace, dra_api_version)


def test_dra_autopartition_claim_repartitions_gpu(
    layout, request, autopartition_install, gpu_cluster, dra_driver_namespace, environment
):
    """Test that a claim repartitions the GPU, and the layout is shared up to its count.

    Allocating a virtual device does not change the hardware; the GPU is
    reconfigured when the kubelet asks the driver to prepare the claim. The share
    count comes from the capacity the device publishes, not from a fixed number.

    Validates:
        - The claim is allocated and reserved, and its Pod runs
        - The node reports the GPU in the claimed layout
        - amd-smi inside the container reports the same layout
        - As many Pods as the published partition count run on that one GPU
        - The next Pod is not given a slice of it
        - A GPU with no sysfs product_name is published under the amd-smi market name

    Fixtures:
        layout: Compute layout under test, one per compute mode the model supports
        autopartition_install: DRA driver installed with the AutoPartition gate on
        gpu_cluster: Testbed node list, the source of the model's supported layouts
        dra_driver_namespace: Namespace the claims and Pods are created in

    kubectl equivalents:
        kubectl get resourceslices -o yaml        # capacity gpu.amd.com/partitions
        kubectl exec -n <namespace> <pod> -- amd-smi partition -c --json

    Expected outcome:
        The GPU is repartitioned to the claimed layout and shared by exactly as many
        Pods as it advertises
    """
    autopartition_util.check_claim_repartitions_gpu(environment, request, gpu_cluster, dra_driver_namespace, layout)


def test_dra_autopartition_whole_gpu_request_refused(
    request, autopartition_install, gpu_cluster, dra_driver_namespace, environment,
    dra_api_version
):
    """Test that an amd.com/gpu request is refused rather than given a partition.

    Every GPU on the node is put into cpx by a claim of its own, so no whole GPU is
    left. Serving the request a slice would hand a workload a fraction of a GPU
    where it asked for one.

    Fills the node and verifies:
      1. amd.com/gpu is mapped onto the whole-GPU DeviceClass before the node is filled
      2. Every GPU really is in cpx before the request is made
      3. The amd.com/gpu Pod reaches a scheduler decision and does not run
      4. Nothing is allocated to it on a partitioned GPU
    """
    autopartition_util.check_whole_gpu_request_refused(environment, request, gpu_cluster, dra_driver_namespace, dra_api_version)


def test_dra_autopartition_one_layout_per_gpu(
    request, autopartition_install, gpu_cluster, dra_driver_namespace, environment
):
    """Test that a GPU holds one compute layout at a time, while others are unaffected.

    Compute layout is restricted per GPU, the memory mode per node. Both layouts
    here share one memory mode, so nothing triggers an amdgpu reload. The second
    layout is claimed right after the first, so the scheduler has to refuse it
    before the GPU has finished changing.

    Validates:
        - A second layout on that GPU stays Pending, both right after the first claim and
          once the first Pod runs, and the first Pod is undisturbed
        - With two GPUs, another GPU runs a different compute layout at the same time
        - Once the first claim is released, the second is allocated and runs

    Fixtures:
        autopartition_install: DRA driver installed with the AutoPartition gate on
        gpu_cluster: Testbed node list, used to find a node supporting both layouts
        dra_driver_namespace: Namespace the claims and Pods are created in

    kubectl equivalents:
        kubectl get resourceclaims -n <namespace> -o yaml
        kubectl get pods -n <namespace>

    Expected outcome:
        One layout per GPU is enforced without disturbing the GPU already in use
    """
    autopartition_util.check_one_layout_per_gpu(environment, request, gpu_cluster, dra_driver_namespace)


def test_dra_autopartition_memory_mode_taints(
    request, autopartition_install, gpu_cluster, dra_driver_namespace, environment
):
    """Test that a claim's memory mode taints every device on the node needing another.

    The memory mode is node-wide, so once one GPU is in a mode no device wanting a
    different one can be allocated anywhere on that node, including whole GPUs on
    GPUs that are otherwise idle.

    Validates:
        - Devices needing another memory mode carry the conflict taint, on every GPU
        - Devices sharing the claim's memory mode do not
        - A claim for a different memory mode is not allocated
        - The Pod holding the node's memory mode is not evicted
        - Releasing the last claim clears the taints

    Fixtures:
        autopartition_install: DRA driver installed with the AutoPartition gate on
        gpu_cluster: Testbed node list, the source of the model's memory modes
        dra_driver_namespace: Namespace the claims and Pods are created in

    kubectl equivalents:
        kubectl get resourceslices -o yaml        # spec.devices[].taints

    Expected outcome:
        gpu.amd.com/memory-partition-conflict NoExecute blocks every device in another
        memory mode until the last claim on the node is released
    """
    autopartition_util.check_memory_mode_taints(environment, request, gpu_cluster, dra_driver_namespace)


def test_dra_autopartition_memory_mode_per_node(
    request, autopartition_install, gpu_cluster, dra_driver_namespace, environment
):
    """Test that one node's memory mode restricts that node only.

    The memory mode is node-wide, not cluster-wide. With one node held in a memory mode
    other than nps1, a layout that mode blocks there must still run on a second node.

    Validates:
        - The held node's devices needing another memory mode carry the conflict taint
        - The second node's devices carry none before it has a claim, and afterwards none in
          its own memory mode
        - A claim for a layout blocked on the held node runs on the second node
        - Each node reports its own layout

    Fixtures:
        autopartition_install: DRA driver installed with the AutoPartition gate on
        gpu_cluster: Testbed node list; the case skips without two GPU nodes
        dra_driver_namespace: Namespace the claims and Pods are created in

    kubectl equivalents:
        kubectl get resourceslices -o yaml        # spec.devices[].taints, per node

    Expected outcome:
        A memory-mode conflict is confined to the node whose memory mode was set
    """
    autopartition_util.check_memory_mode_per_node(environment, request, gpu_cluster, dra_driver_namespace)


def test_dra_autopartition_layout_reuse_without_reload(
    request, autopartition_install, gpu_cluster, dra_driver_namespace, environment
):
    """Test that a claim for a layout the node already holds does not reload the driver.

    The partition is only changed when a claim asks for something different, and is
    never reset when a Pod exits. A reload is detected by the node's amdgpu module load
    time, which advances each time the module is loaded.

    Validates:
        - The first claim, which changes the memory mode, does reload
        - A second claim for the same layout runs without another reload
        - The node keeps the layout after its Pods are removed
        - A fresh claim for that layout runs, still without a reload

    Fixtures:
        autopartition_install: DRA driver installed with the AutoPartition gate on
        gpu_cluster: Testbed node list, the source of a layout outside the default mode
        dra_driver_namespace: Namespace the claims and Pods are created in

    kubectl equivalents:
        kubectl logs -n <namespace> <kubelet-plugin-pod>        # modprobe lines
        kubectl get resourceslices -o yaml

    Expected outcome:
        amdgpu is reloaded once, for the memory-mode change, and not again
    """
    autopartition_util.check_layout_reuse_without_reload(environment, request, gpu_cluster, dra_driver_namespace)


def test_dra_autopartition_unsupported_layout(
    request, autopartition_install, gpu_cluster, dra_driver_namespace, environment
):
    """Test that a layout the hardware cannot provide is not quietly handed over.

    The advertised set may be wider than what a model supports. Claiming one of
    those layouts may be refused at scheduling or fail when the kubelet prepares it;
    which happens is recorded, with the claim, the Pod and the GPU's real mode.

    Validates:
        - The Pod does not run on a GPU that was left in another layout
        - Where the refusal happened, and the GPU's real mode, are logged either way

    Fixtures:
        autopartition_install: DRA driver installed with the AutoPartition gate on
        gpu_cluster: Testbed node list, the source of the model's supported layouts
        dra_driver_namespace: Namespace the claim and Pod are created in

    kubectl equivalents:
        kubectl get resourceslices -o yaml
        kubectl describe pod -n <namespace> <pod>

    Expected outcome:
        The claim is refused, or its preparation fails - never served from a GPU in a
        different layout
    """
    autopartition_util.check_unsupported_layout(environment, request, gpu_cluster, dra_driver_namespace)


def test_dra_autopartition_spx_device_class_without_extended_resource_name(
    request, autopartition_install, environment, dra_api_version
):
    """Test the whole-GPU DeviceClass still exists when the extended resource name is cleared.

    With AutoPartition on, deviceClass.extendedResourceName is applied to gpu.amd.com-spx
    and not to gpu.amd.com. Setting it to "" omits the field.

    Validates:
        - gpu.amd.com-spx exists with the gate on and the setting cleared
        - Neither gpu.amd.com nor gpu.amd.com-spx carries extendedResourceName

    Fixtures:
        autopartition_install: Applies the gate, and set_gate applies the cleared setting here
        dra_api_version: DRA API version, for reading the DeviceClasses

    kubectl equivalents:
        helm upgrade <release> <chart> --set featureGates.AutoPartition=true \\
            --set deviceClass.extendedResourceName=
        kubectl get deviceclass gpu.amd.com-spx -o jsonpath='{.spec.extendedResourceName}'

    Expected outcome:
        gpu.amd.com-spx exists and neither DeviceClass maps an extended resource name
    """
    global Logger

    spx_class_name = f"{dra_util.DEVICE_CLASS_NAME}-spx"

    # Registered before the cleared setting is applied, so a failure still leaves the gate on
    request.addfinalizer(lambda: autopartition_install.set_gate({GATE_VALUE_KEY: "true"}))

    applied, detail = autopartition_install.set_gate(
        {GATE_VALUE_KEY: "true", "deviceClass.extendedResourceName": ""}
    )
    K8Helper.triage(
        environment,
        applied,
        f"DRA driver not ready with the extended resource name cleared: {detail}",
    )

    # Both DeviceClasses are updated separately
    def spx_class_without_name():
        names = autopartition_util.extended_resource_names(dra_api_version, spx_class_name)
        spx_exists, _, _ = dra_util.verify_device_class_exists(
            dra_api_version, spx_class_name
        )
        return (
            spx_exists and not any(names.values()),
            f"{names}, {spx_class_name} exists={spx_exists}",
        )

    cleared, detail = dra_util.wait_until(
        spx_class_without_name, f"{spx_class_name} present without an extended resource name"
    )
    K8Helper.triage(
        environment,
        cleared,
        f"With AutoPartition on and the extended resource name cleared, expected "
        f"{spx_class_name} to exist and no DeviceClass to carry the field - {detail}",
    )
    Logger.info(f"✓ {spx_class_name} exists with no extended resource name")


def test_dra_autopartition_device_metadata_on_partition_device(
    request, autopartition_install, gpu_cluster, dra_driver_namespace, environment
):
    """Test that a Pod holding a partition device gets its DeviceMetadata with both gates on.

    DeviceMetadata and AutoPartition were built separately and have not run together. The
    metadata should describe a partition device as it does a whole GPU, and neither gate
    should stop the other working. Needs Kubernetes 1.37, where the metadata file is on
    once the driver's gate is.

    Validates:
        - The plugin reports DeviceMetadata enabled once both gates are on
        - A claim for a cpx device is allocated, its Pod runs, and the node reports the
          GPU in that layout
        - The Pod finds a metadata file for the device it was given, whose
          computePartition, memoryPartition, gpuIndex and pciAddr match the slice

    Fixtures:
        autopartition_install: Applies the AutoPartition gate, and set_gate adds DeviceMetadata
        gpu_cluster: Testbed node list, used to find a node that supports cpx
        dra_driver_namespace: Namespace the driver and the test Pod run in

    kubectl equivalents:
        helm upgrade <release> <chart> -n <namespace> --reset-values \\
            --set featureGates.AutoPartition=true --set featureGates.DeviceMetadata=true
        kubectl exec <pod> -n <namespace> -- cat <metadata file>

    Expected outcome:
        The partition is created and the Pod's metadata describes it
    """
    global Logger

    namespace = dra_driver_namespace
    verify_from = dra_util.DRA_FEATURE_GATES["DeviceMetadata"]["verify_from"]
    if not k8_util.k8_version_at_least(*verify_from):
        found = k8_util.k8_get_version_tuple()
        pytest.skip(
            f"DeviceMetadata is on from Kubernetes {verify_from[0]}.{verify_from[1]}, "
            f"cluster is {found[0]}.{found[1]}"
        )

    target_node, cpx_layout = autopartition_util.gpu_node_supporting(
        gpu_cluster,
        lambda profiles: next(iter(sorted(p for p in profiles if p.startswith("CPX"))), ""),
    )
    if not target_node:
        pytest.skip("No node on this cluster supports a cpx layout")

    # The Helm release covers every GPU node, so the upgrade restarts the plugin on all of them
    gpu_nodes = [node.host_name for node in gpu_cluster.cluster_nodes if node.is_gpu_node()]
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

    # Registered before the gate is changed, so a failed upgrade still restores it
    request.addfinalizer(lambda: autopartition_install.set_gate({GATE_VALUE_KEY: "true"}))
    applied, detail = autopartition_install.set_gate(
        {GATE_VALUE_KEY: "true", "featureGates.DeviceMetadata": "true"}
    )
    K8Helper.triage(
        environment, applied, f"DRA driver not ready with both gates on: {detail}"
    )
    reported, detail = dra_util.plugin_log_contains(
        namespace, "DeviceMetadata feature gate enabled"
    )
    K8Helper.triage(
        environment, reported, f"The plugin did not report DeviceMetadata enabled - {detail}"
    )

    device = autopartition_util.device_for_layout(target_node, cpx_layout)
    K8Helper.triage(
        environment, device is not None, f"Node {target_node} advertises no device for {cpx_layout}"
    )
    claim_name, pod_name = "metadata-partition-claim", "metadata-partition-pod"
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(namespace, pod_names=[pod_name], claim_names=[claim_name])
    request.addfinalizer(lambda: dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment))
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace, pod_names=[pod_name], claim_names=[claim_name]
        )
    )
    autopartition_util.start_claimed_pod(
        namespace, environment, claim_name, pod_name,
        autopartition_util.pinned_layout_selector(device), target_node,
    )
    failed_pods = k8_util.k8_check_pod_running(namespace, [common.PodInfo(pod_name, 1, 1)])
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{pod_name} claiming {cpx_layout} did not reach Running - {failed_pods}",
    )

    target_pci = dra_util.get_device_pci_address(device)
    node_layout = "_".join(dra_util.read_gpu_partition_modes(gpu_cluster, target_node).get(target_pci, ()))
    K8Helper.triage(
        environment,
        node_layout == cpx_layout,
        f"Node {target_node} reports GPU {target_pci} in '{node_layout}' after a "
        f"{cpx_layout} claim was prepared, expected '{cpx_layout}'",
    )

    ret_code, output, ret_stderr = k8_util.exec_command_in_pod(
        namespace, ["cat", dra_util.device_metadata_path(claim_name)], pod_name
    )
    K8Helper.triage(
        environment, ret_code == 0, f"{pod_name} has no metadata file with both gates on: {ret_stderr}"
    )
    dra_util.check_device_metadata(
        environment, f"{cpx_layout} partition device", output, claim_name, namespace,
        target_node, ["computePartition", "memoryPartition", "gpuIndex", "pciAddr"],
    )
    Logger.info(f"✓ {pod_name} read DeviceMetadata for its {cpx_layout} partition device")


def test_dra_autopartition_multi_device_claim(
    request, autopartition_install, gpu_cluster, dra_driver_namespace, environment
):
    """Test that one claim for several devices gets one from each GPU, whole or partitioned.

    Each GPU advertises one device per layout, so a claim for four devices of one layout
    spreads across four GPUs. Run on an idle node, since the claim needs four GPUs free
    and the memory mode is shared across the node.

    Validates:
        - A claim for four spx devices is given four whole GPUs, one per GPU, and runs
        - A claim for four cpx devices is given four cpx devices, one per GPU, and runs
        - The node reports each of those GPUs in the layout claimed

    Fixtures:
        autopartition_install: DRA driver installed with the AutoPartition gate on
        gpu_cluster: Testbed node list, used to find a node with four or more GPUs
        dra_driver_namespace: Namespace the claim and Pod are created in

    kubectl equivalents:
        kubectl get resourceclaims -n <namespace> -o yaml
        kubectl get resourceslices -o yaml

    Expected outcome:
        Four devices of the claimed layout, each on its own GPU
    """
    autopartition_util.check_multi_device_claim(environment, request, gpu_cluster, dra_driver_namespace)
