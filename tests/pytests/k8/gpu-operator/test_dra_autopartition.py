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

import os
import time
import types
import logging
import pytest
import lib.amdgpu as amdgpu_util
import lib.common as common
import lib.k8_util as k8_util
import lib.spec_util as spec_util
import lib.dra_util as dra_util
import lib.dra_autopartition_util as autopartition_util
import lib.metric_util as metric_util
from lib.util import K8Helper

Logger = logging.getLogger("k8.gpu-operator.test_dra_autopartition")

pytestmark = pytest.mark.dra_gate("AutoPartition")

# Extended resource the chart maps by default
DEFAULT_EXTENDED_RESOURCE = autopartition_util.DEFAULT_EXTENDED_RESOURCE


def pytest_generate_tests(metafunc):
    """Parametrize the repartition test with the cpx and dpx layouts this model supports"""
    autopartition_util.parametrize_repartition_layouts(metafunc)


def _skip_if_operator_cannot_reload(environment):
    """Skip on the operator release known not to let the plugin Pod reload amdgpu

    That release's plugin Pod has no /lib/modules mount and no KMM_DRIVER_ENABLED, so a
    memory-mode change, which reloads the driver, cannot complete through it. Keyed on the
    version rather than on what is observed, so a fault on any other release still fails.
    """
    version = (environment.gpu_operator_version or "").split("-")[0]
    if version == "v1.5.1":
        pytest.skip(
            f"GPU operator {version} gives the plugin Pod no /lib/modules mount, so it "
            f"cannot reload amdgpu for a memory-mode change; covered by the Helm chart install"
        )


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
def deviceconfig_install(
    request, gpu_cluster, images, gpu_operator_install, environment, dra_api_version
):
    """
    Install DeviceConfig with the DRA driver and the AutoPartition gate enabled.

    Resets partition state and removes the DeviceConfig on teardown, including when
    setup itself fails partway.
    """
    global Logger

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(
        environment, ret_code == 0 and bool(gpu_nodes), "No AMD GPU nodes found in cluster"
    )

    test_config = {
        "metadata.namespace": environment.gpu_operator_namespace,
        "driver.enable": True,
        "devicePlugin.enableDevicePlugin": False,
        "draDriver.enable": True,
        "draDriver.cmdLineArguments": {"feature-gates": "AutoPartition=true"},
        "configManager.enable": False,
        "metricsExporter.enable": False,
        "testRunner.enable": False,
    }
    test_config.update(images)

    test_cfg_map = spec_util.build_deviceconfig_cr_template(
        test_config, gpu_nodes, "dra_autopartition", environment.amdgpu_driver_spec
    )
    devicecfg_list = []

    def delete_deviceconfigs():
        for devcfg_name in devicecfg_list:
            k8_util.k8_delete_deviceconfig_cr(
                environment.gpu_operator_namespace, devcfg_name
            )

    request.addfinalizer(delete_deviceconfigs)

    for spec_name, tcfg in test_cfg_map.items():
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, tcfg
        )
        ret_code, _, ret_stderr = k8_util.k8_create_deviceconfig_cr(cr_spec)
        devicecfg_list.append(tcfg["metadata.name"])
        K8Helper.triage(
            environment,
            ret_code == 0,
            f"Failed to create deviceconfig '{spec_name}': {ret_stderr}",
        )

    K8Helper.check_deviceconfig_status(environment, devicecfg_list)
    for devcfg in devicecfg_list:
        K8Helper.wait_kmm_worker_completion(environment, devcfg)

    ok, err = dra_util.verify_dra_driver_pods_running(
        environment.gpu_operator_namespace, len(gpu_nodes)
    )
    K8Helper.triage(environment, ok, f"DRA driver not ready with AutoPartition on: {err}")

    K8Helper.capture_rocm_version(
        environment.gpu_operator_namespace,
        "dra-driver",
        [("draDriver.image", "plugin")],
    )

    # Runs before delete_deviceconfigs, while the driver is still installed
    request.addfinalizer(
        lambda: dra_util.reset_auto_partition_state(
            gpu_cluster, environment.gpu_operator_namespace, environment
        )
    )

    node_names = [
        node.host_name for node in gpu_cluster.cluster_nodes if node.is_gpu_node()
    ]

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

    # Put right any layout a run killed before its finalizers left behind
    dra_util.reset_auto_partition_state(
        gpu_cluster, environment.gpu_operator_namespace, environment
    )

    return types.SimpleNamespace(test_cfg_map=test_cfg_map)


@pytest.fixture(autouse=True)
def start_state(deviceconfig_install, gpu_cluster, environment):
    """Fail a test before it runs when an earlier test or run left the cluster in a state
    it cannot start from"""
    autopartition_util.check_start_state(environment, gpu_cluster)


def test_dra_autopartition_advertises_partition_devices(
    deviceconfig_install, gpu_cluster, environment, dra_api_version, images
):
    """
    Test the AutoPartition gate advertises the layouts each GPU's sysfs allows.

    A partition-capable GPU is advertised once per compute-and-memory combination, instead
    of once as a whole GPU. The driver starts from six layouts and keeps those the GPU's
    available_compute_partition and the node's available_memory_partition allow, so the
    expected set is read from the node. The model's supported list is only logged.

    Reads what each node publishes and verifies:
      1. A partition-capable GPU advertises exactly the layouts its sysfs allows, out of
         SPX_NPS1, DPX_NPS1, DPX_NPS2, QPX_NPS1, CPX_NPS1 and CPX_NPS4; any missing or
         unexpected layout is named
      2. A GPU that cannot be partitioned advertises exactly one device
      3. Each device carries the attributes an AutoPartition device must publish
      4. Every device's capacity value is the GPU's total, and its requestPolicy.default is
         the share of one partition
      5. The node publishes one gpu-<index>-mutex counter set per GPU
    """
    autopartition_util.check_advertises_partition_devices(environment, gpu_cluster, images)


def test_dra_autopartition_gate_off_leaves_node_working(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test turning AutoPartition off leaves a node whose GPUs are whole working.

    Turning the gate off reloads the driver, which republishes whatever state it
    finds. A node left in a partitioned layout is skipped: what the slice publishes for it
    is an open question, so no test covers it yet.

    Cordons every GPU node, since the gate is set on the DeviceConfig and reaches all
    of them, turns the gate off and verifies:
      1. No claim in the cluster is allocated on any GPU node when the gate changes
      2. The node advertises one device per GPU again
      3. extendedResourceName is back on gpu.amd.com and gpu.amd.com-spx is gone
      4. An amd.com/gpu request is served, and the Pod sees one GPU
      5. No Pod on the node is left Failed
    """
    def set_gate(enabled):
        cmd_line_args = {"feature-gates": "AutoPartition=true"} if enabled else {}
        applied, detail = dra_util.set_dra_driver_cmdline_arguments(
            deviceconfig_install.test_cfg_map,
            environment.gpu_operator_version,
            cmd_line_args,
        )
        if not applied:
            Logger.error(
                f"Failed to set draDriver.cmdLineArguments to {cmd_line_args}: {detail}"
            )
        return applied

    autopartition_util.check_gate_off_leaves_node_working(
        environment, request, gpu_cluster, environment.gpu_operator_namespace, dra_api_version,
        set_gate, lambda: autopartition_util.skip_if_operator_lacks_extended_resource(environment),
    )


def test_dra_autopartition_spx_device_class(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test the spx DeviceClass carries the extended resource name while the gate is on.

    An amd.com/gpu request cannot constrain itself to whole GPUs, so with
    AutoPartition on the extended resource name moves to a second DeviceClass that
    offers only whole GPUs.

    Runs an amd.com/gpu Pod with GPUs free and verifies:
      1. gpu.amd.com-spx carries extendedResourceName and gpu.amd.com does not
      2. The claim generated for the Pod names gpu.amd.com-spx
      3. The device it is given is a whole GPU in SPX
    """
    autopartition_util.skip_if_operator_lacks_extended_resource(environment)
    autopartition_util.check_spx_device_class(environment, request, gpu_cluster, environment.gpu_operator_namespace, dra_api_version)


def test_dra_autopartition_claim_repartitions_gpu(
    layout, request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test a claim repartitions the GPU, and the layout is shared up to its count.

    Allocating a virtual device does not change the hardware; the GPU is
    reconfigured when the kubelet asks the driver to prepare the claim.

    Claims one layout on one GPU and verifies:
      1. The claim is allocated and reserved, and its Pod runs
      2. The node reports the GPU in the claimed layout
      3. amd-smi inside the container reports the same layout
      4. As many Pods as the published partition count run on that one GPU
      5. The next Pod is not given a slice of it
    """
    if not layout.endswith("_NPS1"):
        _skip_if_operator_cannot_reload(environment)
    autopartition_util.check_claim_repartitions_gpu(environment, request, gpu_cluster, environment.gpu_operator_namespace, layout)


def test_dra_autopartition_whole_gpu_request_refused(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test an amd.com/gpu request is refused rather than given a partition.

    Every GPU on the node is put into cpx by a claim of its own, so no whole GPU is
    left. Serving the request a slice would hand a workload a fraction of a GPU
    where it asked for one.

    Fills the node and verifies:
      1. amd.com/gpu is mapped onto the whole-GPU DeviceClass before the node is filled
      2. Every GPU really is in cpx before the request is made
      3. The amd.com/gpu Pod reaches a scheduler decision and does not run
      4. Nothing is allocated to it on a partitioned GPU
    """
    autopartition_util.skip_if_operator_lacks_extended_resource(environment)
    autopartition_util.check_whole_gpu_request_refused(environment, request, gpu_cluster, environment.gpu_operator_namespace, dra_api_version)


def test_dra_autopartition_one_layout_per_gpu(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test a GPU holds one compute layout at a time, while others are unaffected.

    Compute layout is restricted per GPU, the memory mode per node. Both layouts
    here share one memory mode, so nothing triggers an amdgpu reload. The second
    layout is claimed right after the first, so the scheduler has to refuse it
    before the GPU has finished changing.

    Holds one GPU with cpx and verifies:
      1. A second layout on that GPU stays Pending, both right after the first claim and
         once the first Pod runs, and the first Pod is undisturbed
      2. With two GPUs, another GPU runs a different compute layout at the same time
      3. Once the first claim is released, the second is allocated and runs
    """
    autopartition_util.check_one_layout_per_gpu(environment, request, gpu_cluster, environment.gpu_operator_namespace)


def test_dra_autopartition_memory_mode_taints(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test a claim's memory mode taints every device on the node needing another one.

    The memory mode is node-wide, so once one GPU is in a mode no device wanting a
    different one can be allocated anywhere on that node, including whole GPUs on
    GPUs that are otherwise idle.

    Holds one GPU in a non-default memory mode and verifies:
      1. Devices needing another memory mode carry the conflict taint, on every GPU
      2. Devices sharing the claim's memory mode do not
      3. A claim for a different memory mode is not allocated
      4. The Pod holding the node's memory mode is not evicted
      5. Releasing the last claim clears the taints
    """
    _skip_if_operator_cannot_reload(environment)
    autopartition_util.check_memory_mode_taints(environment, request, gpu_cluster, environment.gpu_operator_namespace)


def test_dra_autopartition_memory_mode_per_node(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test one node's memory mode restricts that node only.

    The memory mode is node-wide, not cluster-wide. With one node held in a memory mode
    other than nps1, a layout that mode blocks there must still run on a second node.

    Needs two GPU nodes and verifies:
      1. The held node's devices needing another memory mode carry the conflict taint
      2. The second node's devices carry none before it has a claim, and afterwards none in
         its own memory mode
      3. A claim for a layout blocked on the held node runs on the second node
      4. Each node reports its own layout
    """
    _skip_if_operator_cannot_reload(environment)
    autopartition_util.check_memory_mode_per_node(environment, request, gpu_cluster, environment.gpu_operator_namespace)


def test_dra_autopartition_layout_reuse_without_reload(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test a claim for a layout the node already holds does not reload the driver.

    The partition is only changed when a claim asks for something different, and is
    never reset when a Pod exits. A reload is detected by the node's amdgpu module load
    time, which advances each time the module is loaded.

    Runs two scenarios on one node and verifies:
      1. The first claim, which changes the memory mode, does reload
      2. A second claim for the same layout runs without another reload
      3. The node keeps the layout after its Pods are removed
      4. A fresh claim for that layout runs, still without a reload
    """
    _skip_if_operator_cannot_reload(environment)
    autopartition_util.check_layout_reuse_without_reload(environment, request, gpu_cluster, environment.gpu_operator_namespace)


def test_dra_autopartition_unsupported_layout(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test a layout the hardware cannot provide is not quietly handed over.

    The advertised set may be wider than what a model supports. Claiming one of
    those layouts may be refused at scheduling or fail when the kubelet prepares it;
    which happens is recorded, with the claim, the Pod and the GPU's real mode.

    Claims an advertised layout the model does not support and verifies the Pod does
    not run on a GPU that was left in another layout.
    """
    autopartition_util.check_unsupported_layout(environment, request, gpu_cluster, environment.gpu_operator_namespace)


def test_dra_autopartition_multi_device_claim(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test one claim for several devices gets one from each GPU, whole or partitioned.

    Each GPU advertises one device per layout, so a claim for four devices of one layout
    spreads across four GPUs. Run on an idle node, since the claim needs four GPUs free
    and the memory mode is shared across the node.

    Claims four spx devices, then four cpx devices, and verifies:
      1. Each claim is given four devices of that layout, one per GPU, and its Pod runs
      2. The node reports each of those GPUs in the layout claimed
    """
    autopartition_util.check_multi_device_claim(environment, request, gpu_cluster, environment.gpu_operator_namespace)


def _set_keys_until_teardown(request, deviceconfig_install, environment, keys):
    """Set DeviceConfig keys and put their earlier values back when the test ends

    The restore is registered before the change, so a change that fails partway is still
    undone. A key that was not set before goes back to None, which the CR generator treats
    as absent.

    Returns:
        Tuple of (applied, detail)
    """
    cfg, version = deviceconfig_install.test_cfg_map, environment.gpu_operator_version
    before = {name: {key: tcfg.get(key) for key in keys} for name, tcfg in cfg.items()}

    def restore():
        for name, values in before.items():
            dra_util.set_deviceconfig_keys({name: cfg[name]}, version, values)

    request.addfinalizer(restore)
    return dra_util.set_deviceconfig_keys(cfg, version, keys)


def test_dra_autopartition_with_metrics_exporter(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test a repartition while the metrics exporter is reading the GPUs.

    The exporter holds the GPUs open and is not covered by the driver's device taints, so
    whether a repartition succeeds, and what it does to monitoring, is not settled. Those
    outcomes go in the log for the report and are not asserted.

    Runs the exporter as a Pod, applies a compute-only repartition and logs:
      1. Whether the Pod claiming the layout runs
      2. The exporter's readings, with the Pod's phase, from the claim until it settles
      3. The node's real layout and the plugin log lines about the partition

    Verifies before the claim:
      1. The DeviceConfig takes the exporter settings and an exporter Pod runs on every
         GPU node
      2. The exporter is reading the GPUs
      3. The node advertises a device for the layout

    Verifies after cleanup:
      1. Every device is published again
      2. The exporter is reading the GPUs again
    """
    global Logger

    namespace = environment.gpu_operator_namespace
    layout = "CPX_NPS1"

    target_node, _ = autopartition_util.gpu_node_supporting(
        gpu_cluster, lambda profiles: layout in profiles
    )
    if not target_node:
        pytest.skip(f"No node on this cluster supports {layout}")
    gpu_nodes = [node for node in gpu_cluster.cluster_nodes if node.is_gpu_node()]
    exporter_node = next(node for node in gpu_nodes if node.host_name == target_node)
    published_before = sorted(
        device["name"]
        for device in dra_util.get_amd_gpu_devices_from_slices(node_name=target_node)
    )

    port = 32500
    applied, detail = _set_keys_until_teardown(
        request, deviceconfig_install, environment,
        {
            "metricsExporter.enable": True,
            "metricsExporter.serviceType": "NodePort",
            "metricsExporter.nodePort": port,
        },
    )
    K8Helper.triage(
        environment, applied, f"The DeviceConfig did not take the exporter settings: {detail}"
    )
    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo("metrics-exporter", len(gpu_nodes), 1)], sleep_time=20
    )
    K8Helper.triage(environment, not failed_pods, f"Exporter Pods not ready: {failed_pods}")

    def exporter_reading_gpus():
        ret_code, content, _ = exporter_node.http_get(port, "metrics", retries=1)
        if ret_code != 0:
            return False
        names = (name[4:] if name.startswith("amd_") else name for name in metric_util.parse_metric_data(content))
        return any(name.startswith("gpu_") and name != "gpu_nodes_total" for name in names)

    reading, _ = dra_util.wait_until(
        lambda: (exporter_reading_gpus(), "not reading GPUs"),
        f"exporter reading GPUs on {target_node}",
    )
    K8Helper.triage(
        environment, reading, f"Before the claim, the exporter on {target_node} is not reading GPUs"
    )

    device = autopartition_util.device_for_layout(target_node, layout)
    K8Helper.triage(
        environment, device is not None, f"Node {target_node} advertises no device for {layout}"
    )
    claim_name, pod_name = "exporter-claim", "exporter-pod"
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(namespace, pod_names=[pod_name], claim_names=[claim_name])
    request.addfinalizer(lambda: dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment))
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace, pod_names=[pod_name], claim_names=[claim_name]
        )
    )

    started, timeline = time.time(), []

    def pod_settled():
        ret_code, pods = k8_util.k8_get_pods(namespace, pod_name_pattern=pod_name)
        phase = pods[0]["status"]["phase"] if ret_code == 0 and pods else "unknown"
        timeline.append((round(time.time() - started), phase, exporter_reading_gpus()))
        return phase in ("Running", "Failed"), f"phase {phase}"

    autopartition_util.start_claimed_pod(
        namespace, environment, claim_name, pod_name,
        autopartition_util.pinned_layout_selector(device), target_node,
    )
    _, detail = dra_util.wait_until(pod_settled, f"{pod_name} settled", timeout=300)
    Logger.info(
        f"exporter during a {layout} repartition on {target_node} "
        f"(seconds, Pod phase, exporter reading GPUs): {timeline}; {detail}"
    )
    node_modes = dra_util.read_gpu_partition_modes(gpu_cluster, target_node)
    Logger.info(f"{target_node} reports its GPUs as {node_modes}")
    for pod in dra_util.get_live_dra_driver_pods(namespace, node_name=target_node):
        _, logs, _ = k8_util.k8_get_pod_logs(pod["metadata"]["name"], namespace, since="30m")
        Logger.info(
            f"Plugin log lines about the partition on {target_node}: "
            f"{[line for line in (logs or '').splitlines() if 'artition' in line][-10:]}"
        )

    dra_util.cleanup_pods_and_claims(namespace, pod_names=[pod_name], claim_names=[claim_name])
    dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment)
    published, detail = dra_util.wait_until(
        lambda: (
            sorted(
                device["name"]
                for device in dra_util.get_amd_gpu_devices_from_slices(node_name=target_node)
            ) == published_before,
            f"devices were {published_before}",
        ),
        f"devices published again on {target_node}",
    )
    K8Helper.triage(
        environment, published, f"After the repartition, {target_node} does not publish its devices again: {detail}"
    )
    reading, _ = dra_util.wait_until(
        lambda: (exporter_reading_gpus(), "not reading GPUs"),
        f"exporter reading GPUs again on {target_node}",
    )
    K8Helper.triage(
        environment, reading, f"After the repartition, the exporter on {target_node} is not reading GPUs again"
    )
    Logger.info(f"✓ {target_node} ended consistent with the exporter reading its GPUs")


def test_dra_autopartition_with_managed_components(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test AutoPartition beside the operator's metrics exporter and Device Config Manager.

    The operator manages both next to the DRA driver, and Device Config Manager also
    partitions GPUs, so whether the operator copes with the combination is not settled.
    Those outcomes go in the log for the report and are not asserted.

    Enables both with an empty partition profile list, so Device Config Manager never
    changes a layout, applies a compute-only repartition and logs:
      1. Each managed component's Pods and restarts, before and after the claim, and
         whether they reach Running
      2. What the DeviceConfig status and the Warning events say about the combination
      3. Whether the Pod claiming the layout runs, and the plugin log lines about the partition

    Verifies before the claim:
      1. The partition profile ConfigMap is created and the DeviceConfig takes the
         component settings
      2. The node advertises a device for the layout

    Verifies after cleanup:
      1. Every device is published again
      2. The DRA driver Pods are running
    """
    global Logger

    namespace = environment.gpu_operator_namespace
    layout = "CPX_NPS1"
    configmap = "config-map-dra-managed-components"
    components = ("metrics-exporter", "device-config-manager")

    target_node, _ = autopartition_util.gpu_node_supporting(
        gpu_cluster, lambda profiles: layout in profiles
    )
    if not target_node:
        pytest.skip(f"No node on this cluster supports {layout}")
    gpu_nodes = [node for node in gpu_cluster.cluster_nodes if node.is_gpu_node()]
    published_before = sorted(
        device["name"]
        for device in dra_util.get_amd_gpu_devices_from_slices(node_name=target_node)
    )

    k8_util.k8_delete_configmap(namespace, configmap)
    ret_code, _, ret_stderr = k8_util.k8_create_configmap(
        namespace, configmap, os.path.join("lib", "files", "partitioning_no_profiles.json"), "config.json"
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to create {configmap}: {ret_stderr}"
    )
    request.addfinalizer(lambda: k8_util.k8_delete_configmap(namespace, configmap))
    applied, detail = _set_keys_until_teardown(
        request, deviceconfig_install, environment,
        {
            "metricsExporter.enable": True,
            "metricsExporter.serviceType": "NodePort",
            "metricsExporter.nodePort": 32500,
            "configManager.enable": True,
            "configManager.config": configmap,
        },
    )
    K8Helper.triage(
        environment, applied, f"The DeviceConfig did not take the component settings: {detail}"
    )

    def component_state():
        state = {}
        for name in components:
            _, pods = k8_util.k8_get_pods(namespace, pod_name_pattern=name)
            state[name] = [
                (
                    pod["status"]["phase"],
                    sum(c["restart_count"] for c in pod["status"].get("container_statuses") or []),
                )
                for pod in pods or []
            ]
        return state

    def all_running():
        state = component_state()
        return all(
            len(state[name]) == len(gpu_nodes) and all(phase == "Running" for phase, _ in state[name])
            for name in components
        ), f"{state}"

    _, detail = dra_util.wait_until(all_running, "managed components running", timeout=300)
    Logger.info(f"Managed components with AutoPartition on (phase, restarts per Pod): {detail}")
    for devcfg in deviceconfig_install.test_cfg_map.values():
        info = k8_util.k8_get_deviceconfigs_info(namespace).get(devcfg["metadata.name"], {})
        Logger.info(f"DeviceConfig {devcfg['metadata.name']} status: {info.get('status')}")
    _, events, _ = k8_util.k8_get_events(namespace)
    Logger.info(
        f"Warning events in {namespace}: "
        f"{[f'{event.reason}: {event.message}' for event in events.items if event.type == 'Warning'][-10:]}"
    )

    device = autopartition_util.device_for_layout(target_node, layout)
    K8Helper.triage(
        environment, device is not None, f"Node {target_node} advertises no device for {layout}"
    )
    claim_name, pod_name = "managed-components-claim", "managed-components-pod"
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(namespace, pod_names=[pod_name], claim_names=[claim_name])
    request.addfinalizer(lambda: dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment))
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace, pod_names=[pod_name], claim_names=[claim_name]
        )
    )

    def pod_settled():
        ret_code, pods = k8_util.k8_get_pods(namespace, pod_name_pattern=pod_name)
        phase = pods[0]["status"]["phase"] if ret_code == 0 and pods else "unknown"
        return phase in ("Running", "Failed"), f"phase {phase}"

    autopartition_util.start_claimed_pod(
        namespace, environment, claim_name, pod_name,
        autopartition_util.pinned_layout_selector(device), target_node,
    )
    _, detail = dra_util.wait_until(pod_settled, f"{pod_name} settled", timeout=300)
    Logger.info(f"The Pod claiming {layout} on {target_node}: {detail}")
    Logger.info(f"Managed components after the repartition: {component_state()}")
    for pod in dra_util.get_live_dra_driver_pods(namespace, node_name=target_node):
        _, logs, _ = k8_util.k8_get_pod_logs(pod["metadata"]["name"], namespace, since="30m")
        Logger.info(
            f"Plugin log lines about the partition on {target_node}: "
            f"{[line for line in (logs or '').splitlines() if 'artition' in line][-10:]}"
        )

    dra_util.cleanup_pods_and_claims(namespace, pod_names=[pod_name], claim_names=[claim_name])
    dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment)
    published, detail = dra_util.wait_until(
        lambda: (
            sorted(
                device["name"]
                for device in dra_util.get_amd_gpu_devices_from_slices(node_name=target_node)
            ) == published_before,
            f"devices were {published_before}",
        ),
        f"devices published again on {target_node}",
    )
    K8Helper.triage(
        environment, published, f"After the repartition, {target_node} does not publish its devices again: {detail}"
    )
    ok, err = dra_util.verify_dra_driver_pods_running(namespace, len(gpu_nodes))
    K8Helper.triage(environment, ok, f"After the repartition the DRA driver is not running: {err}")
    Logger.info(f"✓ {target_node} ended consistent with the exporter and Device Config Manager deployed")
