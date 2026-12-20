#!/usr/bin/python3

'''
 Copyright (c) Advanced Micro Devices, Inc. All rights reserved.

 Licensed under the Apache License, Version 2.0 (the \"License\");
 you may not use this file except in compliance with the License.
 You may obtain a copy of the License at

      http://www.apache.org/licenses/LICENSE-2.0

 Unless required by applicable law or agreed to in writing, software
 distributed under the License is distributed on an \"AS IS\" BASIS,
 WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 See the License for the specific language governing permissions and
 limitations under the License.
'''

import pytest
import os
import re
import logging
import time
from lib import common
import lib.helm_util as helm_util
import lib.dra_util as dra_util
import lib.k8_util as k8_util
import lib.spec_util as spec_util
import lib.npd_util as npd_util
import lib.anr_util as anr_util
from lib.util import K8Helper

Logger = logging.getLogger("k8.conftest")

@pytest.fixture(scope="session")
def inbox_driver_skip(environment):
    if environment.amdgpu_driver_spec["driver-deployment"] == "inbox":
        pytest.skip("Using inbox amdgpu driver - skip")
    return

@pytest.fixture(scope="module", autouse=True)
def skip_module_below_dra_gate_minimum(request):
    """Skip a whole module marked `pytestmark = pytest.mark.dra_gate("<gate>")` when the
    cluster is older than that gate's minimum Kubernetes version, or the driver image
    older than its minimum release.

    Module scope matters: pytest sets up module-scoped fixtures such as the driver install
    before function-scoped ones, so a function-scoped skip would run after an install that
    turned the gate on, and the case would error instead of skipping. The hook
    pytest_runtest_setup cannot do this either, since the Kubernetes client is not connected
    yet when it runs for the first test."""
    marker = request.node.get_closest_marker("dra_gate")
    if marker:
        dra_util.skip_unless_dra_gate_supported(
            marker.args[0], dra_util.get_dra_driver_version(request.getfixturevalue("images"))
        )


@pytest.fixture(scope="session")
def gpu_operator_release_name(environment):
    return "gpu-operator"

@pytest.fixture(scope="session")
def exporter_release_name():
    return "device-metrics-exporter"

@pytest.fixture(scope="session", autouse=True)
def init_testbed(request, gpu_cluster, gpu_operator_release_name, exporter_release_name, environment, suite_namespaces):
    global Logger
    all_namespaces = list(suite_namespaces)

    Logger.info(f"Namespaces for secret initialization: {all_namespaces}")

    def _cleanup_steps():
        # cleanup
        K8Helper.delete_debug_pods(all_namespaces + ["default"])

        # remove gpu-operator helm-chart
        if hasattr(environment, "gpu_operator_namespace"):
            # Force-delete any DeviceConfigs (strips finalizers from stale CRs left by canceled runs)
            k8_util.k8_force_delete_all_deviceconfigs(environment.gpu_operator_namespace)

            if helm_util.is_helm_release_present(gpu_cluster, gpu_operator_release_name, environment.gpu_operator_namespace):
                Logger.warn(f"helm {gpu_operator_release_name} is already present - cleanup")
                helm_util.helm_uninstall_with_recovery(gpu_cluster, gpu_operator_release_name,
                                                       environment.gpu_operator_namespace)

        if hasattr(environment, "exporter_namespace"):
            if helm_util.is_helm_release_present(gpu_cluster, exporter_release_name, environment.exporter_namespace):
                Logger.warn(f"helm {exporter_release_name} is already present - cleanup")
                helm_util.helm_uninstall_with_recovery(gpu_cluster, exporter_release_name,
                                                       environment.exporter_namespace)

        # Remove stale labels and taints from nodes (remediating, metricsexporter health, driver-upgrade taints)
        k8_util.k8_cleanup_stale_node_state()

    Logger.info("Cleanup before starting test session")
    _cleanup_steps()

    # Init k8 cluster
    if not k8_util.k8_init_cluster(gpu_cluster, all_namespaces):
        pytest.fail("k8_init_cluster failed — could not create pull secrets. Aborting session.")
    yield
    Logger.info("Cleanup after starting test session")
    _cleanup_steps()
    return


@pytest.fixture(scope="module")
def gpu_operator_install(gpu_cluster, gpu_operator_release_name, all_images, environment):
    global Logger
    images = all_images.get('gpu-operator', {})

    # cleanup
    devcfg_map = k8_util.k8_get_deviceconfigs_info(environment.gpu_operator_namespace)
    for devcfg_name, _ in devcfg_map.items():
        ret_code, ret_stdout, ret_stderr = k8_util.k8_delete_deviceconfig_cr(environment.gpu_operator_namespace, devcfg_name)
        if ret_code != 0:
            Logger.error(f"Failed to delete deviceconfig name: {devcfg_name}, error : {ret_stderr}")
    time.sleep(10)

    if helm_util.is_helm_release_present(gpu_cluster, gpu_operator_release_name, environment.gpu_operator_namespace):
        Logger.warn(f"helm {gpu_operator_release_name} is already present - cleanup")
        helm_util.helm_uninstall_with_recovery(gpu_cluster, gpu_operator_release_name,
                                               environment.gpu_operator_namespace)
        #k8_util.k8_delete_namespace(environment.gpu_operator_namespace)

    if images.get("gpu-operator.repo", None):
        helm_util.helm_add_repo(gpu_cluster, images.get("gpu-operator.repo-name"), images.get("gpu-operator.repo"))

    for api_version in ("v1", "v1beta2", "v1beta1"):
        ret_code, _, _ = k8_util.k8_delete_custom_resource("resource.k8s.io", api_version, "deviceclasses", "", "gpu.amd.com")
        if ret_code == 0:
            Logger.warning("Deleted pre-existing DeviceClass 'gpu.amd.com' before helm install")
            break

    secret_list = []
    for entry in gpu_cluster.k8_secrets["secrets"]:
        secret_list.append(entry["name"])
    values_yaml = os.path.join(environment.logdir, f"values_{environment.gpu_operator_version}.yaml")
    if spec_util.generate_helmchart_deployment_config(environment.gpu_operator_version, images, secret_list, values_yaml):
        Logger.debug(f"Generated values.yaml for helm-chart install command, {values_yaml}")
    else:
        values_yaml = None

    options = {
        "crds.defaultCR.install" : "false",
    }

    anr_util.apply_anr_guard(options, Logger)

    ret_code, ret_stdout, ret_stderr = helm_util.helm_install(gpu_cluster, gpu_operator_release_name,
                                                              environment.gpu_operator_namespace,
                                                              images.get('gpu-operator.helm-chart', None),
                                                              environment.gpu_operator_version, values_yaml, **options)
    if ret_code != 0:
        Logger.error(f"Failed to install helm chart for {gpu_operator_release_name}")
        Logger.error(f"Stdout: {ret_stdout}")
        Logger.error(f"Stderr: {ret_stderr}")
    K8Helper.triage(environment, (ret_code == 0), f"Failed to install {gpu_operator_release_name}")
    K8Helper.watch_for_daemon_rollout(environment, environment.gpu_operator_namespace, len(gpu_cluster.cluster_nodes))
    gpu_pods_ready = k8_util.k8_wait_for_pods_ready(environment.gpu_operator_namespace, timeout=300)
    K8Helper.triage(environment, gpu_pods_ready,
                    f"One or more gpu-operator pods failed to reach Running state within 300s "
                    f"(image pull failure likely)")
    time.sleep(30)
    yield
    # cleanup - remove any deviceconfigs and then gpu-operator helm-chart
    devcfg_map = k8_util.k8_get_deviceconfigs_info(environment.gpu_operator_namespace)
    for devcfg_name, _ in devcfg_map.items():
        ret_code, ret_stdout, ret_stderr = k8_util.k8_delete_deviceconfig_cr(environment.gpu_operator_namespace, devcfg_name)
        if ret_code != 0:
            Logger.error(f"Failed to delete deviceconfig name: {devcfg_name}, error : {ret_stderr}")
    time.sleep(10)

    ret_code, ret_stdout, ret_stderr = helm_util.helm_uninstall_with_recovery(gpu_cluster, gpu_operator_release_name, environment.gpu_operator_namespace)
    K8Helper.triage(environment, (ret_code == 0), f"Failed to uninstall {gpu_operator_release_name} helm-chart, error: {ret_stderr}")
    return

@pytest.fixture(scope="session")
def network_operator_release_name():
    return "amd-network-operator"

@pytest.fixture(scope="module")
def network_operator_install(gpu_cluster, gpu_operator_install, network_operator_release_name,
                              all_images, environment):
    """Install network-operator helm chart after GPU operator pre-requisite."""
    global Logger
    images = all_images.get('network-operator', {})

    if helm_util.is_helm_release_present(gpu_cluster, network_operator_release_name,
                                         environment.network_operator_namespace):
        Logger.warning(f"helm {network_operator_release_name} is already present - cleanup")
        helm_util.helm_uninstall_with_recovery(gpu_cluster, network_operator_release_name,
                                               environment.network_operator_namespace)

    if images.get('network-operator.repo', None):
        helm_util.helm_add_repo(gpu_cluster,
                                images.get('network-operator.repo-name'),
                                images.get('network-operator.repo'))

    secret_list = []
    for entry in gpu_cluster.k8_secrets["secrets"]:
        secret_list.append(entry["name"])
    values_yaml = os.path.join(environment.logdir,
                               f"netop_values_{environment.network_operator_version}.yaml")
    if spec_util.generate_helmchart_deployment_config(environment.network_operator_version, images, secret_list, values_yaml):
        Logger.debug(f"Generated values.yaml for network-operator helm-chart install, {values_yaml}")
    else:
        values_yaml = None

    ret_code, ret_stdout, ret_stderr = helm_util.helm_install(
        gpu_cluster, network_operator_release_name,
        environment.network_operator_namespace,
        images.get('network-operator.helm-chart', None),
        environment.network_operator_version,
        values_yaml,
        **{"kmm.enabled": "false", "node-feature-discovery.enabled": "false"},
    )
    if ret_code != 0:
        Logger.error(f"Failed to install helm chart for {network_operator_release_name}")
        Logger.error(f"Stdout: {ret_stdout}")
        Logger.error(f"Stderr: {ret_stderr}")
    K8Helper.triage(environment, (ret_code == 0),
                    f"Failed to install {network_operator_release_name}")
    nic_node_count = len([n for n in gpu_cluster.cluster_nodes if n.is_nic_node()])
    K8Helper.watch_for_daemon_rollout(environment, environment.network_operator_namespace,
                                      nic_node_count)
    time.sleep(30)

    yield

    # Strip NodeFeatureDiscovery finalizers before uninstalling — the NFD controller
    # is removed by helm/olm, so it can no longer process foreground-deletion finalizers,
    # leaving the namespace stuck Terminating indefinitely.
    k8_util.k8_force_delete_all_node_feature_discoveries(environment.network_operator_namespace)

    ret_code, ret_stdout, ret_stderr = helm_util.helm_uninstall_with_recovery(
        gpu_cluster, network_operator_release_name, environment.network_operator_namespace)
    K8Helper.triage(environment, (ret_code == 0),
                    f"Failed to uninstall {network_operator_release_name} helm-chart, error: {ret_stderr}")
    return

@pytest.fixture(scope="module")
def deploy_npd_daemonset(gpu_cluster, environment):
    global Logger
    Logger.info("Deploy node-problem-detector with default configuration")
    ret_code, ret_stdout, ret_stderr = npd_util.init_npd_k8(gpu_cluster, environment)
    K8Helper.triage(environment, (ret_code == 0), f"Failed to deploy npd daemon-set, error: {ret_stderr}")
    yield
    Logger.info("Cleanup node-problem-detector")
    npd_util.fini_npd_k8(gpu_cluster, environment)
    return

@pytest.fixture(scope="module")
def argo_workflow_setup(environment):
    """
    Dummy Argo Workflows fixture for vanilla Kubernetes.

    On vanilla Kubernetes, the GPU Operator installs Argo Workflows automatically
    when ANR (Auto Node Remediation) is enabled via Helm chart installation.

    This fixture exists as a no-op placeholder to maintain test compatibility
    between vanilla Kubernetes and OpenShift environments.

    For OpenShift (which requires manual Argo installation), the real implementation
    is in tests/pytests/openshift/conftest.py.

    Returns:
        dict: Information indicating Argo is managed by GPU Operator
            - namespace: GPU Operator namespace (where Argo controller runs)
            - installed_by_fixture: False (GPU Operator manages it)
            - managed_by: "gpu-operator"
    """
    global Logger

    Logger.info("Using dummy argo_workflow_setup fixture - GPU Operator manages Argo on vanilla K8s")

    # Return info matching the OpenShift fixture interface
    argo_info = {
        "namespace": environment.gpu_operator_namespace,
        "installed_by_fixture": False,
        "managed_by": "gpu-operator",
        "platform": "vanilla-kubernetes"
    }

    yield argo_info

    # No cleanup needed - GPU Operator manages Argo lifecycle
    Logger.debug("No Argo cleanup needed - managed by GPU Operator")
    return

