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

import pdb
import pytest
import pprint
import sys
import os
import re
import time
import json
import logging
import yaml
import lib.helm_util as helm_util
import lib.k8_util as k8_util
import lib.dra_util as dra_util
import lib.dra_autopartition_util as autopartition_util
import lib.amdgpu as amdgpu_util
import lib.common as common
from lib.util import K8Helper

Logger = logging.getLogger("k8.test_dra_driver_install")

# DRA driver chart name constant
DRA_DRIVER_CHART_NAME = "k8s-gpu-dra-driver"

# Host kernel modules, needed because the driver runs modprobe from inside the pod
LIB_MODULES_PATH = "/lib/modules"
PLUGIN_CONTAINER_NAME = "plugin"

# Set on the plugin pod, and granted to it, when the node's amdgpu module is KMM-managed
KMM_DRIVER_ENABLED_ENV = "KMM_DRIVER_ENABLED"
NODE_MODULES_CONFIGS_RESOURCE = "nodemodulesconfigs"
KMM_REQUIRED_VERBS = {"get", "list", "delete"}

# Extended resource the chart maps by default
DEFAULT_EXTENDED_RESOURCE = "amd.com/gpu"


def check_amd_gpu_deviceclass_exists(environment, deviceclass_name="gpu.amd.com"):
    """Check if AMD GPU DeviceClass exists

    Args:
        environment: Test environment object (contains cached dra_api_version)
        deviceclass_name: Name of the DeviceClass to check (default: gpu.amd.com)

    Returns:
        tuple: (bool, str) - (exists, deviceclass_name or error_message)
    """
    # Use cached DRA API version from environment
    dra_api_version = dra_util.get_dra_api_version(environment)
    if not dra_api_version:
        error_msg = "DRA API not available in this cluster"
        Logger.error(error_msg)
        return False, error_msg

    # Use existing k8_util helper
    # kubectl equivalent: kubectl get deviceclasses.resource.k8s.io
    ret_code, device_classes, err = k8_util.k8_get_custom_resource_objects(
        group="resource.k8s.io",
        version=dra_api_version,
        plural="deviceclasses"
    )

    if ret_code != 0:
        error_msg = f"Error checking DeviceClass: {err}"
        Logger.error(error_msg)
        return False, error_msg

    for dc in device_classes:
        dc_name = dc.get("metadata", {}).get("name", "")
        if dc_name == deviceclass_name:
            return True, dc_name

    return False, f"DeviceClass '{deviceclass_name}' not found"


def check_dra_driver_pods(dra_driver_release_name, dra_driver_namespace, environment, gpu_cluster):
    """Check that all DRA driver pods are running

    Args:
        dra_driver_release_name: Name of the Helm release
        dra_driver_namespace: Namespace where DRA driver is installed
        environment: Test environment
        gpu_cluster: GPU cluster object for hardware-based GPU node detection
    """
    gpu_node_count = sum(1 for node in gpu_cluster.cluster_nodes if node.is_gpu_node())
    K8Helper.triage(
        environment, gpu_node_count > 0, "No AMD GPU nodes found in cluster"
    )

    # Wait for all DRA driver pods to be created and running
    # DRA driver typically runs as a DaemonSet on GPU nodes
    # Pod name format: {release-name}-{chart-name}-kubeletplugin
    pod_name_prefix = f"{dra_driver_release_name}-{DRA_DRIVER_CHART_NAME}-kubeletplugin"
    exp_pod_list = [
        common.PodInfo(pod_name_prefix, gpu_node_count, 1),
    ]

    failed_pods = k8_util.k8_check_pod_running(dra_driver_namespace, exp_pod_list)
    K8Helper.triage(
        environment,
        not failed_pods,
        f"One or more DRA driver pods are not ready - {failed_pods}",
    )

    Logger.info(f"All DRA driver pods are running ({gpu_node_count} pod(s))")


def check_dra_driver_resource_class(environment):
    """Check that AMD GPU DeviceClass is created

    Args:
        environment: Test environment
    """
    # Wait a bit for DeviceClass to be created
    time.sleep(10)

    # Check if AMD GPU DeviceClass exists
    amd_gpu_class_found, message = check_amd_gpu_deviceclass_exists(environment, "gpu.amd.com")
    
    if amd_gpu_class_found:
        Logger.info(f"Found AMD GPU DeviceClass: {message}")
    else:
        Logger.error(f"AMD GPU DeviceClass not found: {message}")

    K8Helper.triage(
        environment,
        amd_gpu_class_found,
        "AMD GPU DeviceClass 'gpu.amd.com' not found",
    )


def check_dra_driver_lib_modules_mount(
    dra_driver_release_name, dra_driver_namespace, environment
):
    """Check the plugin pod mounts the host's /lib/modules read-only

    The driver reloads the amdgpu module by running modprobe inside the plugin pod, so
    the pod needs the host's kernel modules.

    kubectl equivalent:
        kubectl get pods -n <namespace> -o yaml
        # expect a hostPath volume for /lib/modules and a read-only mount in the plugin container

    Args:
        dra_driver_release_name: Name of the Helm release
        dra_driver_namespace: Namespace where DRA driver is installed
        environment: Test environment
    """
    pod_name_prefix = f"{dra_driver_release_name}-{DRA_DRIVER_CHART_NAME}-kubeletplugin"

    ret_code, pods = k8_util.k8_get_pods(
        dra_driver_namespace, pod_name_pattern=pod_name_prefix
    )
    K8Helper.triage(environment, ret_code == 0, "Failed to get DRA driver pods")
    K8Helper.triage(
        environment,
        bool(pods),
        f"No DRA driver pods found matching '{pod_name_prefix}'",
    )

    for pod in pods or []:
        pod_name = pod["metadata"]["name"]

        volume_names = [
            volume["name"]
            for volume in pod["spec"].get("volumes") or []
            if (volume.get("host_path") or {}).get("path") == LIB_MODULES_PATH
        ]
        K8Helper.triage(
            environment,
            bool(volume_names),
            f"Pod {pod_name}: no hostPath volume for {LIB_MODULES_PATH}",
        )

        plugin_container = next(
            (
                container
                for container in pod["spec"].get("containers") or []
                if container["name"] == PLUGIN_CONTAINER_NAME
            ),
            None,
        )
        K8Helper.triage(
            environment,
            plugin_container is not None,
            f"Pod {pod_name}: no container named '{PLUGIN_CONTAINER_NAME}'",
        )

        mounts = [
            mount
            for mount in plugin_container.get("volume_mounts") or []
            if mount.get("name") in volume_names
            and mount.get("mount_path") == LIB_MODULES_PATH
        ]
        K8Helper.triage(
            environment,
            bool(mounts),
            f"Pod {pod_name}: container '{PLUGIN_CONTAINER_NAME}' does not mount "
            f"{LIB_MODULES_PATH}",
        )

        K8Helper.triage(
            environment,
            all(mount.get("read_only") is True for mount in mounts),
            f"Pod {pod_name}: {LIB_MODULES_PATH} is mounted writable, expected read-only",
        )

        Logger.info(f"Pod {pod_name}: {LIB_MODULES_PATH} is mounted read-only")


def check_dra_driver_logs_no_errors(dra_driver_namespace, environment):
    """Check that DRA driver pods have no critical errors in logs

    Args:
        dra_driver_namespace: Namespace where DRA driver is installed
        environment: Test environment
    """
    # Get all DRA driver pods
    # kubectl equivalent: kubectl get pods -n <namespace>
    ret_code, pods = k8_util.k8_get_pods(dra_driver_namespace)
    K8Helper.triage(environment, ret_code == 0, "Failed to get DRA driver pods")

    error_found = False
    for pod in pods:
        pod_name = pod["metadata"]["name"]
        # Check for DRA driver pods (k8s-gpu-dra-driver in the name)
        if DRA_DRIVER_CHART_NAME in pod_name:
            # Check pod logs for errors
            # kubectl equivalent: kubectl logs <pod_name> -n <namespace>
            ret_code, logs, error = k8_util.k8_get_pod_logs(
                pod_name, dra_driver_namespace
            )
            if ret_code == 0:
                # Look for common error patterns
                error_patterns = [
                    "fatal error",
                    "panic:",
                    "failed to start",
                    "connection refused",
                ]

                for pattern in error_patterns:
                    if pattern.lower() in logs.lower():
                        Logger.error(
                            f"Found error pattern '{pattern}' in pod {pod_name} logs"
                        )
                        error_found = True
            else:
                Logger.warn(f"Could not retrieve logs for pod {pod_name}")

    K8Helper.triage(
        environment, not error_found, "Critical errors found in DRA driver pod logs"
    )
    
    Logger.info("DRA driver pods have no critical errors")


@pytest.fixture(autouse=True, scope="module")
def skip_module(environment):
    """Skip if not testing on K8s or if K8s version doesn't support DRA"""
    if environment.deployment_mode != "k8":
        pytest.skip(
            f"Skipping DRA driver testcases for {environment.deployment_mode} deployment"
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


def test_dra_driver_install(
    gpu_cluster,
    dra_driver_release_name,
    dra_driver_namespace,
    dra_driver_install,
    environment,
    images,
):
    """Test DRA driver installation via Helm chart.

    This test validates that the DRA driver has been successfully installed
    and is running correctly in the cluster.

    Validates:
        - Helm release is deployed with status "deployed"
        - DRA driver namespace exists
        - DRA driver pods are running
        - The plugin pod mounts the host's /lib/modules read-only, for releases that have it
        - No critical errors in pod logs

    Fixtures:
        dra_driver_install: Installs DRA driver before test runs

    kubectl equivalents:
        helm list -n <namespace>
        kubectl get namespaces
        kubectl get pods -n <namespace>
        kubectl logs <pod-name> -n <namespace>

    Expected outcome:
        DRA driver is fully installed and operational
    """
    global Logger

    # Verify Helm release is deployed
    ret_code, ret_stdout, ret_stderr = helm_util.helm_list(
        gpu_cluster, dra_driver_namespace
    )
    K8Helper.triage(environment, (ret_code == 0), "Failed to list helm-charts")

    dra_driver_running = False
    for chart in json.loads(ret_stdout):
        if chart["name"] == dra_driver_release_name and chart["status"] == "deployed":
            dra_driver_running = True
            Logger.info(f"DRA driver helm chart is deployed: {chart}")

    K8Helper.triage(
        environment,
        dra_driver_running,
        f"helm-chart {dra_driver_release_name} is not in expected state",
    )

    # Check if DRA driver namespace is created
    # kubectl equivalent: kubectl get namespaces
    ret_code, k8_namespaces = k8_util.k8_get_namespaces()
    K8Helper.triage(
        environment, (ret_code == 0), "Error checking k8-namespaces from cluster"
    )
    K8Helper.triage(
        environment,
        (
            len(
                list(
                    filter(
                        lambda x: x["metadata"]["name"] == dra_driver_namespace,
                        k8_namespaces,
                    )
                )
            )
            == 1
        ),
        f"Could not find {dra_driver_namespace} namespace in the cluster",
    )

    # Check DRA driver pods are running
    Logger.info("Checking DRA driver pods...")
    check_dra_driver_pods(dra_driver_release_name, dra_driver_namespace, environment, gpu_cluster)

    # Check the plugin pod can reach the host's kernel modules
    if dra_util.is_driver_feature_supported(
        "libModulesMount", dra_util.get_dra_driver_version(images)
    ):
        Logger.info("Checking /lib/modules mount on the plugin pod...")
        check_dra_driver_lib_modules_mount(
            dra_driver_release_name, dra_driver_namespace, environment
        )

    # Check AMD GPU DeviceClass is created
    Logger.info("Checking AMD GPU DeviceClass...")
    check_dra_driver_resource_class(environment)

    # Check DRA driver logs for errors
    Logger.info("Checking DRA driver logs for errors...")
    check_dra_driver_logs_no_errors(dra_driver_namespace, environment)

    Logger.info("DRA driver installation validation complete")


def test_dra_driver_gpu_node_labels(dra_driver_install, gpu_cluster, environment):
    """Test that GPU nodes have appropriate labels for DRA.

    This test validates that nodes with AMD GPUs have been properly labeled
    with the required feature labels for DRA resource discovery.

    Validates:
        - All GPU nodes have 'feature.node.kubernetes.io/amd-gpu=true' label
        - Label is present and set to correct value

    Fixtures:
        dra_driver_install: Ensures DRA driver is installed

    kubectl equivalents:
        kubectl get nodes -o jsonpath='{.items[*].metadata.labels}'

    Expected outcome:
        All GPU nodes have AMD GPU feature label
    """
    global Logger

    if environment.amdgpu_driver_spec["driver-deployment"] == "inbox":
        pytest.skip("Inbox driver mode: node labeller not installed, skipping label check")

    # Get GPU nodes via hardware detection (lspci-based, no label dependency)
    hw_gpu_nodes = [node for node in gpu_cluster.cluster_nodes if node.is_gpu_node()]
    K8Helper.triage(environment, len(hw_gpu_nodes) > 0, "No AMD GPU nodes found in cluster")

    # Get all K8s node objects to read their labels
    ret_code, all_k8s_nodes = k8_util.k8_get_nodes()
    K8Helper.triage(environment, ret_code == 0, "Failed to get K8s nodes")

    # Build a map of hostname -> K8s node dict for quick lookup
    k8s_node_map = {
        k8_util.k8_get_node_hostname(n): n
        for n in all_k8s_nodes
        if k8_util.k8_get_node_hostname(n)
    }

    for node in hw_gpu_nodes:
        node_name = node.host_name
        k8s_node = k8s_node_map.get(node_name)
        K8Helper.triage(
            environment,
            k8s_node is not None,
            f"GPU node '{node_name}' not found in K8s node list",
        )

        labels = k8s_node["metadata"].get("labels", {})
        has_amd_gpu_label = (
            "feature.node.kubernetes.io/amd-gpu" in labels
            or "feature.node.kubernetes.io/amd-vgpu" in labels
        )

        K8Helper.triage(
            environment,
            has_amd_gpu_label,
            f"Node {node_name} missing AMD GPU feature labels",
        )

        Logger.info(f"Node {node_name} has proper AMD GPU labels for DRA")


def test_dra_driver_uninstall(
    gpu_cluster,
    dra_driver_release_name,
    dra_driver_namespace,
    dra_driver_install,
    images,
    environment,
    dra_driver_base_values,
):
    """Test DRA driver uninstallation and cleanup.

    This test validates that the DRA driver can be cleanly uninstalled and
    all resources are properly cleaned up. After validation, it reinstalls
    the DRA driver to maintain test isolation.

    Test Flow:
        1. Verify DRA driver is installed
        2. Uninstall DRA driver via Helm
        3. Verify all pods are terminated
        4. Verify DeviceClass is deleted
        5. Reinstall DRA driver (for test isolation)
        6. Verify reinstallation succeeded

    Validates:
        - Helm uninstall succeeds
        - All DRA driver pods are terminated within 30 seconds
        - AMD GPU DeviceClass 'gpu.amd.com' is deleted
        - Reinstall succeeds (pods running)

    Fixtures:
        dra_driver_install: Ensures DRA driver is installed before test
        images: Provides image manifest for reinstallation

    kubectl equivalents:
        helm uninstall <release> -n <namespace>
        kubectl get pods -n <namespace>
        kubectl get deviceclasses.resource.k8s.io
        helm install <release> <chart> -n <namespace>

    Expected outcome:
        DRA driver uninstalls cleanly and reinstalls successfully

    Notes:
        This test should run as part of the full test suite, or explicitly
        when manual cleanup is desired. It maintains test isolation by
        reinstalling after validation.
    """
    global Logger

    # Check if installation exists
    # kubectl equivalent: kubectl get namespaces
    ret_code, k8_namespaces = k8_util.k8_get_namespaces()
    K8Helper.triage(environment, (ret_code == 0), "Error while collecting namespaces")
    namespace_list = list(
        filter(lambda x: x["metadata"]["name"] == dra_driver_namespace, k8_namespaces)
    )
    K8Helper.triage(
        environment,
        (len(namespace_list) == 1),
        f"Missing namespace: {dra_driver_namespace}",
    )

    # Verify helm release exists before uninstalling
    ret_code, ret_stdout, ret_stderr = helm_util.helm_list(
        gpu_cluster, dra_driver_namespace
    )
    K8Helper.triage(environment, (ret_code == 0), "Failed to list helm releases")

    release_exists = False
    for chart in json.loads(ret_stdout):
        if chart["name"] == dra_driver_release_name:
            release_exists = True
            Logger.info(f"Found helm release to uninstall: {chart}")
            break

    K8Helper.triage(
        environment,
        release_exists,
        f"Helm release {dra_driver_release_name} not found for uninstallation",
    )

    # Uninstall DRA driver
    Logger.info(f"Uninstalling DRA driver: {dra_driver_release_name}")
    ret_code, ret_stdout, ret_stderr = helm_util.helm_uninstall(
        gpu_cluster, dra_driver_release_name, dra_driver_namespace
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to uninstall DRA driver: {ret_stderr}"
    )

    # Wait for pods to terminate
    Logger.info("Waiting for DRA driver pods to terminate...")
    time.sleep(30)

    # Verify pods are gone
    # kubectl equivalent: kubectl get pods -n <namespace>
    ret_code, pods = k8_util.k8_get_pods(dra_driver_namespace)
    if ret_code == 0:
        dra_pods = [p for p in pods if DRA_DRIVER_CHART_NAME in p["metadata"]["name"]]
        K8Helper.triage(
            environment,
            len(dra_pods) == 0,
            f"DRA driver pods still exist after uninstall: {[p['metadata']['name'] for p in dra_pods]}",
        )

    # Verify AMD GPU DeviceClass is deleted
    amd_gpu_class_exists, message = check_amd_gpu_deviceclass_exists(environment, "gpu.amd.com")

    if amd_gpu_class_exists:
        Logger.warning(f"AMD GPU DeviceClass 'gpu.amd.com' still exists after uninstall")
    else:
        Logger.info("AMD GPU DeviceClass successfully deleted")

    K8Helper.triage(
        environment,
        not amd_gpu_class_exists,
        "AMD GPU DeviceClass 'gpu.amd.com' was not deleted after uninstall",
    )

    Logger.info("DRA driver successfully uninstalled and cleaned up")

    # Reinstall DRA driver to maintain test isolation
    Logger.info("=" * 70)
    Logger.info("Reinstalling DRA driver for test isolation")
    Logger.info("=" * 70)

    dra_chart = images.get("dra-driver.helm-chart", None)
    dra_version = images.get("dra-driver.version")

    # Add helm repo if using repo:// scheme
    if images.get("dra-driver.repo-name") and images.get("dra-driver.repo"):
        helm_util.helm_add_repo(gpu_cluster, images.get("dra-driver.repo-name"), images.get("dra-driver.repo"))

    K8Helper.triage(
        environment,
        dra_chart is not None,
        "DRA driver helm chart not found in image manifest",
    )

    # Generate values.yaml for DRA driver if needed
    values_yaml = None
    if images.get("image.repository.repository") or images.get("dra-driver-image.repository") or images.get("draDriver.image.repository"):
        values_yaml = os.path.join(
            environment.logdir, f"dra_driver_values_{dra_version}_reinstall.yaml"
        )
        dra_util.generate_dra_driver_values(images, values_yaml)
        Logger.info(f"Using values file: {values_yaml}")

    Logger.info(f"Reinstalling DRA driver:")
    Logger.info(f"  Chart: {dra_chart}")
    Logger.info(f"  Version: {dra_version}")
    Logger.info(f"  Release: {dra_driver_release_name}")
    Logger.info(f"  Namespace: {dra_driver_namespace}")

    ret_code, ret_stdout, ret_stderr = helm_util.helm_install(
        gpu_cluster,
        dra_driver_release_name,
        dra_driver_namespace,
        dra_chart,
        dra_version,
        values_yaml,
        **dra_driver_base_values,
    )

    if ret_code != 0:
        Logger.error(f"Helm reinstall failed: {ret_stderr}")
    K8Helper.triage(
        environment,
        ret_code == 0,
        f"Failed to reinstall DRA driver: {ret_stderr}",
    )

    # Wait for DRA driver pods to be ready
    Logger.info("Waiting for DRA driver pods to be ready after reinstall...")
    time.sleep(30)

    # Verify reinstallation
    ret_code, pods = k8_util.k8_get_pods(dra_driver_namespace)
    K8Helper.triage(environment, ret_code == 0, "Failed to get DRA driver pods after reinstall")

    expected_pod_prefix = f"{dra_driver_release_name}-{DRA_DRIVER_CHART_NAME}"
    dra_pods = [p for p in pods if expected_pod_prefix in p["metadata"]["name"]]

    K8Helper.triage(
        environment,
        len(dra_pods) > 0,
        f"No DRA driver pods found after reinstall (expected prefix: {expected_pod_prefix})",
    )

    Logger.info(f"DRA driver successfully reinstalled - found {len(dra_pods)} pod(s)")
    Logger.info("Test isolation maintained - other tests can run in any order")


def test_dra_driver_device_class_create_false(
    gpu_cluster,
    dra_driver_release_name,
    dra_driver_namespace,
    dra_driver_install,
    images,
    environment,
    dra_driver_base_values,
):
    """Test that deviceClass.create=false prevents DeviceClass creation.

    When the Helm value draDriver.deviceClass.create is set to false, the DRA
    driver should deploy pods normally but NOT create the gpu.amd.com DeviceClass.
    This allows users to manage their own DeviceClass objects.

    Test Flow:
        1. Uninstall existing DRA driver
        2. Reinstall with --set deviceClass.create=false
        3. Verify pods are running
        4. Verify DeviceClass gpu.amd.com does NOT exist
        5. Restore: uninstall and reinstall with default settings

    Fixtures:
        dra_driver_install: Ensures DRA driver is installed before test
        images: Provides image manifest for reinstallation
    """
    global Logger

    # Step 1: Uninstall existing DRA driver
    Logger.info("Uninstalling DRA driver for deviceClass.create=false test")
    ret_code, _, ret_stderr = helm_util.helm_uninstall(
        gpu_cluster, dra_driver_release_name, dra_driver_namespace
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to uninstall DRA driver: {ret_stderr}"
    )
    time.sleep(30)

    # Verify DeviceClass is cleaned up after uninstall
    amd_gpu_class_exists, _ = check_amd_gpu_deviceclass_exists(environment, "gpu.amd.com")
    if amd_gpu_class_exists:
        Logger.warning("DeviceClass gpu.amd.com still exists after uninstall, cleaning up manually")
        dra_api_version = dra_util.get_dra_api_version(environment)
        k8_util.k8_delete_custom_resource(
            group="resource.k8s.io",
            version=dra_api_version,
            plural="deviceclasses",
            namespace=None,
            name="gpu.amd.com",
        )
        time.sleep(5)

    # Step 2: Reinstall with deviceClass.create=false
    Logger.info("Reinstalling DRA driver with deviceClass.create=false")
    dra_chart = images.get("dra-driver.helm-chart", None)
    dra_version = images.get("dra-driver.version")

    if images.get("dra-driver.repo-name") and images.get("dra-driver.repo"):
        helm_util.helm_add_repo(
            gpu_cluster, images.get("dra-driver.repo-name"), images.get("dra-driver.repo")
        )

    K8Helper.triage(
        environment,
        dra_chart is not None,
        "DRA driver helm chart not found in image manifest",
    )

    values_yaml = None
    if (
        images.get("image.repository.repository")
        or images.get("dra-driver-image.repository")
        or images.get("draDriver.image.repository")
    ):
        values_yaml = os.path.join(
            environment.logdir, f"dra_driver_values_{dra_version}_no_deviceclass.yaml"
        )
        dra_util.generate_dra_driver_values(images, values_yaml)

    # Install with deviceClass.create=false via --set; preserve base values
    ret_code, ret_stdout, ret_stderr = helm_util.helm_install(
        gpu_cluster,
        dra_driver_release_name,
        dra_driver_namespace,
        dra_chart,
        dra_version,
        values_yaml,
        **{**dra_driver_base_values, "deviceClass.create": "false"},
    )
    K8Helper.triage(
        environment,
        ret_code == 0,
        f"Failed to install DRA driver with deviceClass.create=false: {ret_stderr}",
    )

    # Step 3: Wait for pods and verify they are running
    Logger.info("Waiting for DRA driver pods...")
    time.sleep(30)

    gpu_node_count = sum(1 for node in gpu_cluster.cluster_nodes if node.is_gpu_node())
    K8Helper.triage(environment, gpu_node_count > 0, "No AMD GPU nodes found in cluster")

    pod_name_prefix = f"{dra_driver_release_name}-{DRA_DRIVER_CHART_NAME}-kubeletplugin"
    expected_pods = [
        common.PodInfo(pod_name_prefix, gpu_node_count, 1),
    ]
    failed_pods = k8_util.k8_check_pod_running(dra_driver_namespace, expected_pods)
    K8Helper.triage(
        environment,
        not failed_pods,
        f"DRA driver pods not ready with deviceClass.create=false - {failed_pods}",
    )
    Logger.info(f"DRA driver pods are running ({gpu_node_count} pod(s))")

    # Step 4: Verify DeviceClass gpu.amd.com was NOT created by the DRA driver chart
    # Note: The GPU operator helm chart also creates a DeviceClass with the same name.
    # We must check ownership via helm annotations to distinguish the two.
    Logger.info("Verifying DeviceClass gpu.amd.com was NOT created by DRA driver chart")
    time.sleep(10)
    dra_api_version = dra_util.get_dra_api_version(environment)
    ret_code, device_classes, err = k8_util.k8_get_custom_resource_objects(
        group="resource.k8s.io", version=dra_api_version, plural="deviceclasses"
    )
    K8Helper.triage(environment, ret_code == 0, f"Failed to get DeviceClasses: {err}")

    dra_driver_created = False
    for dc in (device_classes or []):
        dc_name = dc.get("metadata", {}).get("name", "")
        if dc_name != "gpu.amd.com":
            continue
        annotations = dc.get("metadata", {}).get("annotations", {})
        helm_release = annotations.get("meta.helm.sh/release-name", "")
        helm_ns = annotations.get("meta.helm.sh/release-namespace", "")
        Logger.info(f"  Found DeviceClass gpu.amd.com owned by release='{helm_release}', namespace='{helm_ns}'")
        if helm_release == dra_driver_release_name and helm_ns == dra_driver_namespace:
            dra_driver_created = True

    if not dra_driver_created:
        # DeviceClass may exist from GPU operator — that's expected and fine
        Logger.info("✓ DeviceClass gpu.amd.com was NOT created by DRA driver chart (deviceClass.create=false worked)")
    K8Helper.triage(
        environment,
        not dra_driver_created,
        f"DeviceClass gpu.amd.com was created by DRA driver chart '{dra_driver_release_name}' "
        f"despite deviceClass.create=false",
    )

    # Step 5: Restore — uninstall and reinstall with default settings
    Logger.info("Restoring DRA driver with default deviceClass.create=true")
    ret_code, _, ret_stderr = helm_util.helm_uninstall(
        gpu_cluster, dra_driver_release_name, dra_driver_namespace
    )
    if ret_code != 0:
        Logger.warning(f"Failed to uninstall for restore: {ret_stderr}")
    time.sleep(15)

    ret_code, ret_stdout, ret_stderr = helm_util.helm_install(
        gpu_cluster,
        dra_driver_release_name,
        dra_driver_namespace,
        dra_chart,
        dra_version,
        values_yaml,
        **dra_driver_base_values,
    )
    K8Helper.triage(
        environment,
        ret_code == 0,
        f"Failed to restore DRA driver with defaults: {ret_stderr}",
    )

    time.sleep(30)
    failed_pods = k8_util.k8_check_pod_running(dra_driver_namespace, expected_pods)
    K8Helper.triage(
        environment,
        not failed_pods,
        f"DRA driver pods not ready after restore - {failed_pods}",
    )

    # Verify DeviceClass is back
    amd_gpu_class_exists, _ = check_amd_gpu_deviceclass_exists(
        environment, "gpu.amd.com"
    )
    K8Helper.triage(
        environment,
        amd_gpu_class_exists,
        "DeviceClass gpu.amd.com not restored after reinstall with defaults",
    )

    Logger.info("✓ deviceClass.create=false test completed: DeviceClass creation correctly suppressed")


def test_dra_driver_kmm_driver_enabled(
    gpu_cluster,
    dra_driver_release_name,
    dra_driver_namespace,
    dra_driver_install,
    images,
    environment,
):
    """Test that kubeletPlugin.kmmDriverEnabled controls the KMM setting and permissions.

    Where KMM manages the amdgpu module, the driver cannot reload it with modprobe
    alone. It unloads the module and deletes the node's NodeModulesConfig so the KMM
    operator rebuilds and reloads it. This chart value turns that path on.

    Validates:
        - kmmDriverEnabled=true gives the plugin container KMM_DRIVER_ENABLED=true and
          a ClusterRole granting get, list and delete on nodemodulesconfigs
        - kmmDriverEnabled=false gives neither

    Fixtures:
        dra_driver_install: Ensures the chart and its registry credentials are usable
        images: Provides the chart reference and version

    helm equivalent:
        helm template <release> <chart> --set kubeletPlugin.kmmDriverEnabled=true

    Expected outcome:
        The setting adds both the environment variable and the permissions when on,
        and neither when off
    """
    global Logger

    dra_util.skip_unless_dra_feature_supported(
        "kmmDriverEnabled", dra_util.get_dra_driver_version(images)
    )

    def plugin_kmm_env_value(manifests):
        """KMM_DRIVER_ENABLED on the rendered plugin container, None when not set"""
        for manifest in manifests:
            if manifest.get("kind") != "DaemonSet":
                continue
            pod_spec = manifest.get("spec", {}).get("template", {}).get("spec", {})
            for container in pod_spec.get("containers") or []:
                if container.get("name") != PLUGIN_CONTAINER_NAME:
                    continue
                for env in container.get("env") or []:
                    if env.get("name") == KMM_DRIVER_ENABLED_ENV:
                        return env.get("value")
        return None

    def cluster_role_verbs_on_nodemodulesconfigs(manifests):
        """Verbs the rendered ClusterRoles grant on nodemodulesconfigs"""
        granted_verbs = set()
        for manifest in manifests:
            if manifest.get("kind") != "ClusterRole":
                continue
            for rule in manifest.get("rules") or []:
                if NODE_MODULES_CONFIGS_RESOURCE in (rule.get("resources") or []):
                    granted_verbs.update(rule.get("verbs") or [])
        return granted_verbs

    dra_chart = images.get("dra-driver.helm-chart", None)
    dra_version = images.get("dra-driver.version")

    K8Helper.triage(
        environment,
        dra_chart is not None,
        "DRA driver helm chart not found in image manifest",
    )

    for enabled in (True, False):
        value = "true" if enabled else "false"
        Logger.info(f"Rendering the chart with kubeletPlugin.kmmDriverEnabled={value}")

        ret_code, rendered, ret_stderr = helm_util.helm_template(
            gpu_cluster,
            dra_driver_release_name,
            dra_chart,
            dra_driver_namespace,
            set_values={"kubeletPlugin.kmmDriverEnabled": value},
            version=dra_version,
        )
        K8Helper.triage(
            environment,
            ret_code == 0,
            f"helm template with kmmDriverEnabled={value} failed: {ret_stderr}",
        )

        manifests = [manifest for manifest in yaml.safe_load_all(rendered) if manifest]
        kmm_env_value = plugin_kmm_env_value(manifests)
        granted_verbs = cluster_role_verbs_on_nodemodulesconfigs(manifests)

        Logger.info(
            f"  {KMM_DRIVER_ENABLED_ENV}={kmm_env_value}, "
            f"{NODE_MODULES_CONFIGS_RESOURCE} verbs: {sorted(granted_verbs)}"
        )

        if enabled:
            K8Helper.triage(
                environment,
                kmm_env_value == "true",
                f"kmmDriverEnabled=true: plugin container has "
                f"{KMM_DRIVER_ENABLED_ENV}='{kmm_env_value}', expected 'true'",
            )
            K8Helper.triage(
                environment,
                KMM_REQUIRED_VERBS.issubset(granted_verbs),
                f"kmmDriverEnabled=true: ClusterRole grants {sorted(granted_verbs)} on "
                f"{NODE_MODULES_CONFIGS_RESOURCE}, expected at least "
                f"{sorted(KMM_REQUIRED_VERBS)}",
            )
        else:
            K8Helper.triage(
                environment,
                kmm_env_value is None,
                f"kmmDriverEnabled=false: plugin container has "
                f"{KMM_DRIVER_ENABLED_ENV}='{kmm_env_value}', expected it to be absent",
            )
            K8Helper.triage(
                environment,
                not granted_verbs,
                f"kmmDriverEnabled=false: ClusterRole grants {sorted(granted_verbs)} on "
                f"{NODE_MODULES_CONFIGS_RESOURCE}, expected none",
            )

    Logger.info("✓ kmmDriverEnabled controls the KMM setting and permissions")


def pytest_generate_tests(metafunc):
    """Parametrize the extended resource name test, or emit one skip below 1.36.

    Mapping an extended resource name to a DeviceClass needs Kubernetes 1.36. Without
    this the three names each appear as a separate skipped row for the same reason.
    When the version cannot be read every name is generated and the test skips itself
    at runtime.
    """
    if "extended_resource_name" not in metafunc.fixturenames:
        return

    names = [
        pytest.param(None, DEFAULT_EXTENDED_RESOURCE, id="default"),
        pytest.param("", None, id="cleared"),
        pytest.param("example.com/gpu", "example.com/gpu", id="custom"),
    ]
    try:
        # Connect for ourselves: this runs before any fixture. A GPU probe would
        # start a debug Pod on every node just to read a version
        k8_util.k8_lib_init(os.path.expanduser("~/.kube/config"))
        found = k8_util.k8_get_version_tuple()
    except Exception as e:
        Logger.warning(f"Kubernetes version unreadable at collection: {e}")
        metafunc.parametrize("extended_resource_name, mapped_name", names)
        return

    min_version = tuple(dra_util.DRA_DRIVER_FEATURES["extendedResourceName"]["min_version"])
    if found >= min_version:
        metafunc.parametrize("extended_resource_name, mapped_name", names)
        return

    metafunc.parametrize(
        "extended_resource_name, mapped_name",
        [
            pytest.param(
                None,
                None,
                marks=pytest.mark.skip(
                    reason=f"Mapping an extended resource name to a DeviceClass needs "
                    f"Kubernetes {min_version[0]}.{min_version[1]}+, cluster is "
                    f"{found[0]}.{found[1]}"
                ),
            )
        ],
    )


def test_dra_driver_extended_resource_name(
    request,
    gpu_cluster,
    dra_driver_namespace,
    dra_driver_values,
    environment,
    images,
    extended_resource_name,
    mapped_name,
):
    """Test that DRA serves the configured extended resource name, and only that one.

    A device-plugin pod spec asks for a GPU through resource limits rather than a
    ResourceClaim. The chart puts deviceClass.extendedResourceName on the DeviceClass,
    so Kubernetes maps that name to it and generates the claim for the Pod. Existing
    workloads then keep working unchanged.

    Test Flow:
        1. Install with the setting at its default, cleared, and set to another name
        2. Read the DeviceClass to confirm what it carries
        3. Run Pods asking for the mapped name, for amd.com/gpu, and for the
           per-partition name the device plugin would advertise on this hardware

    Validates:
        - The DeviceClass carries the configured name, and nothing when cleared
        - A Pod asking for the mapped name runs, is given one GPU, and has exactly one
          ResourceClaim generated for it
        - A Pod asking for any other name stays Pending with no claim generated
        - Per-partition names are never carried over, in any of the three installs

    Fixtures:
        dra_driver_values: Applies the Helm setting and restores the default afterwards
        images: Provides the driver release, for the setting's minimum

    kubectl equivalents:
        kubectl get deviceclass gpu.amd.com -o jsonpath='{.spec.extendedResourceName}'
        kubectl get pod <pod> -n <namespace>
        kubectl get resourceclaims -n <namespace>

    Expected outcome:
        Only the configured name is served, and it is served through a generated claim
    """
    global Logger

    dra_util.skip_unless_dra_feature_supported(
        "extendedResourceName", dra_util.get_dra_driver_version(images)
    )

    if extended_resource_name is not None:
        dra_driver_values(
            {"deviceClass.extendedResourceName": extended_resource_name}
        )

    exists, err, device_class = dra_util.verify_device_class_exists(
        dra_util.get_dra_api_version(environment), dra_util.DEVICE_CLASS_NAME
    )
    K8Helper.triage(environment, exists, f"DeviceClass not found: {err}")
    published_name = device_class.get("spec", {}).get("extendedResourceName")
    K8Helper.triage(
        environment,
        published_name == mapped_name,
        f"DeviceClass {dra_util.DEVICE_CLASS_NAME} carries extendedResourceName "
        f"'{published_name}', expected '{mapped_name}'",
    )

    # Names to try in this install: the mapped one is served, every other one is not
    resource_expectations = []
    if mapped_name:
        resource_expectations.append((mapped_name, True))
    if mapped_name != DEFAULT_EXTENDED_RESOURCE:
        resource_expectations.append((DEFAULT_EXTENDED_RESOURCE, False))

    # The device plugin advertises amd.com/<compute>_<memory> for the modes a GPU can be
    # partitioned into. Those names are deliberately not carried over to DRA.
    partition_resource = ""
    for node in gpu_cluster.cluster_nodes:
        if not node.is_gpu_node():
            continue
        partition_profiles = amdgpu_util.get_gpu_features_by_series(node.gpu_series).get(
            "partition_profiles", []
        )
        # Partition modes other than the whole-GPU one
        partitioned_profiles = [
            profile for profile in partition_profiles
            if not profile.lower().startswith("spx")
        ]
        if partition_profiles:
            profile = next(iter(partitioned_profiles or partition_profiles))
            partition_resource = f"amd.com/{profile.lower()}"
            break

    if partition_resource:
        resource_expectations.append((partition_resource, False))
    else:
        Logger.info(
            "No partitionable GPU model on this cluster, skipping the "
            "per-partition resource name"
        )

    created_pods = []

    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            dra_driver_namespace, pod_names=created_pods
        )
    )

    for resource_name, should_be_served in resource_expectations:
        pod_name = "ext-res-" + re.sub(r"[^a-z0-9]+", "-", resource_name.lower()).strip("-")
        # Remove leftovers from a run killed before its finalizers
        dra_util.cleanup_pods_and_claims(dra_driver_namespace, pod_names=[pod_name])

        Logger.info(
            f"Pod {pod_name} asks for {resource_name}, served={should_be_served}"
        )
        ret_code, _, ret_stderr = dra_util.create_pod_with_extended_resource(
            pod_name,
            dra_driver_namespace,
            resource_name,
            image=dra_util.TEST_POD_IMAGE,
        )
        K8Helper.triage(
            environment, ret_code == 0, f"Failed to create Pod {pod_name}: {ret_stderr}"
        )
        created_pods.append(pod_name)

        if should_be_served:
            failed_pods = k8_util.k8_check_pod_running(
                dra_driver_namespace, [common.PodInfo(pod_name, 1, 1)]
            )
            K8Helper.triage(
                environment,
                not failed_pods,
                f"Pod asking for {resource_name} did not reach Running - {failed_pods}",
            )

            gpu_count = dra_util.get_pod_gpu_count(pod_name, dra_driver_namespace)
            K8Helper.triage(
                environment,
                gpu_count == 1,
                f"Pod asking for {resource_name} can see {gpu_count} GPU device(s), "
                f"expected 1",
            )
        else:
            decided, pod = dra_util.wait_for_scheduler_decision(pod_name, dra_driver_namespace)
            K8Helper.triage(
                environment,
                decided,
                f"No scheduler decision for the Pod asking for {resource_name}",
            )
            pod_phase = pod.get("status", {}).get("phase", "Unknown")
            K8Helper.triage(
                environment,
                pod_phase == "Pending",
                f"Pod asking for the unmapped {resource_name} is {pod_phase}, "
                f"expected Pending",
            )

            # An Unschedulable Pod has no node; a Pod Pending for another reason has one
            scheduled_node = pod.get("spec", {}).get("node_name")
            K8Helper.triage(
                environment,
                not scheduled_node,
                f"Pod asking for the unmapped {resource_name} was scheduled onto "
                f"{scheduled_node}, expected Unschedulable - its Pending phase has "
                f"a cause other than that name not being served",
            )

        claims = dra_util.list_resource_claims_owned_by_pod(
            dra_driver_namespace, pod_name, strict=True
        )
        expected_claims = 1 if should_be_served else 0
        K8Helper.triage(
            environment,
            len(claims) == expected_claims,
            f"Pod asking for {resource_name} has {len(claims)} generated "
            f"ResourceClaim(s), expected {expected_claims}",
        )

        if should_be_served:
            allocated = dra_util.get_allocated_devices(claims[0])
            K8Helper.triage(
                environment,
                len(allocated) == 1,
                f"The claim generated for {resource_name} holds "
                f"{sorted(allocated)}, expected one device",
            )

            # v1 nests the request fields under 'exactly', v1beta1 does not
            requests = (claims[0].get("spec", {}).get("devices") or {}).get("requests") or []
            named_classes = {
                (device_request.get("exactly") or device_request).get("deviceClassName")
                for device_request in requests
            }
            K8Helper.triage(
                environment,
                named_classes == {dra_util.DEVICE_CLASS_NAME},
                f"The claim generated for {resource_name} names DeviceClass "
                f"{sorted(named_classes)}, expected {dra_util.DEVICE_CLASS_NAME}",
            )

    Logger.info(
        f"✓ extendedResourceName='{extended_resource_name}': only {mapped_name} is served"
    )


def test_dra_driver_request_styles_coexist(
    request,
    gpu_cluster,
    dra_driver_namespace,
    dra_driver_install,
    environment,
    images,
):
    """Test that both ways of asking for a GPU work side by side on one node.

    A workload can ask for a GPU through resource limits, the way device-plugin pod
    specs do, or through a ResourceClaim it writes itself. Both are served by the same
    driver, so a node must be able to carry one of each at once without the two
    interfering.

    Test Flow:
        1. Find a node advertising at least two devices
        2. Start a Pod using a ResourceClaim the test writes
        3. Start a Pod asking for amd.com/gpu, with no claim of its own
        4. Compare the devices the two were given

    Validates:
        - Both Pods reach Running on the same node
        - Each is given exactly one GPU
        - They hold different devices, so neither is sharing with the other

    Fixtures:
        dra_driver_install: Ensures the DRA driver is installed with its defaults
        images: Provides the driver release, for the setting's minimum

    kubectl equivalents:
        kubectl get pods -n <namespace>
        kubectl get resourceclaims -n <namespace> -o yaml

    Expected outcome:
        The two request styles coexist, each with a GPU of its own

    Notes:
        Skips where no node advertises two devices, since each Pod needs one.
    """
    global Logger

    dra_util.skip_unless_dra_feature_supported(
        "extendedResourceName", dra_util.get_dra_driver_version(images)
    )

    target_node = ""
    for node in gpu_cluster.cluster_nodes:
        if not node.is_gpu_node():
            continue
        devices = dra_util.get_amd_gpu_devices_from_slices(node_name=node.host_name)
        Logger.info(f"Node {node.host_name} advertises {len(devices)} device(s)")
        if len(devices) >= 2:
            target_node = node.host_name
            break

    if not target_node:
        pytest.skip(
            "No node advertises two devices"
        )

    claim_name = "coexist-claim"
    claim_pod_name = "coexist-claim-pod"
    extended_pod_name = "coexist-extended-pod"
    node_selector = {"kubernetes.io/hostname": target_node}
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(
        dra_driver_namespace,
        pod_names=[claim_pod_name, extended_pod_name],
        claim_names=[claim_name],
    )
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            dra_driver_namespace,
            pod_names=[claim_pod_name, extended_pod_name],
            claim_names=[claim_name],
        )
    )

    Logger.info(f"Starting both request styles on node {target_node}")

    ret_code, _, ret_stderr = dra_util.create_resource_claim(
        claim_name, dra_driver_namespace, dra_util.DEVICE_CLASS_NAME
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to create ResourceClaim: {ret_stderr}"
    )

    ret_code, _, ret_stderr = dra_util.create_pod_with_resource_claim(
        claim_pod_name,
        dra_driver_namespace,
        claim_name,
        image=dra_util.TEST_POD_IMAGE,
        node_selector=node_selector,
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to create the claim Pod: {ret_stderr}"
    )

    ret_code, _, ret_stderr = dra_util.create_pod_with_extended_resource(
        extended_pod_name,
        dra_driver_namespace,
        DEFAULT_EXTENDED_RESOURCE,
        image=dra_util.TEST_POD_IMAGE,
        node_selector=node_selector,
    )
    K8Helper.triage(
        environment,
        ret_code == 0,
        f"Failed to create the extended resource Pod: {ret_stderr}",
    )

    failed_pods = k8_util.k8_check_pod_running(
        dra_driver_namespace,
        [
            common.PodInfo(claim_pod_name, 1, 1),
            common.PodInfo(extended_pod_name, 1, 1),
        ],
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"Pods did not reach Running on {target_node} - {failed_pods}",
    )

    for pod_name in (claim_pod_name, extended_pod_name):
        gpu_count = dra_util.get_pod_gpu_count(pod_name, dra_driver_namespace)
        K8Helper.triage(
            environment,
            gpu_count == 1,
            f"Pod {pod_name} can see {gpu_count} GPU device(s), expected 1",
        )

    claim_devices = dra_util.get_allocated_devices(
        dra_util.get_resource_claim(claim_name, dra_driver_namespace)
    )
    generated_claims = dra_util.list_resource_claims_owned_by_pod(
        dra_driver_namespace, extended_pod_name, strict=True
    )
    K8Helper.triage(
        environment,
        len(generated_claims) == 1,
        f"Pod asking for {DEFAULT_EXTENDED_RESOURCE} has {len(generated_claims)} "
        f"generated ResourceClaim(s), expected 1",
    )
    extended_devices = (
        dra_util.get_allocated_devices(generated_claims[0]) if generated_claims else set()
    )

    Logger.info(
        f"Claim Pod holds {sorted(claim_devices)}, "
        f"extended resource Pod holds {sorted(extended_devices)}"
    )
    K8Helper.triage(
        environment,
        bool(claim_devices) and bool(extended_devices),
        f"Claim Pod holds {sorted(claim_devices)}, extended resource Pod holds "
        f"{sorted(extended_devices)}, expected one device each",
    )
    K8Helper.triage(
        environment,
        not (claim_devices & extended_devices),
        f"Both Pods hold {sorted(claim_devices & extended_devices)}, "
        f"expected separate devices",
    )

    Logger.info(f"✓ Both request styles ran on {target_node} with a GPU each")


def test_dra_driver_auto_partition_non_partitionable_gpu(
    dra_driver_values, dra_driver_namespace, gpu_cluster, environment, images, request
):
    """Test that turning AutoPartition on leaves a GPU series that cannot be partitioned alone.

    These GPUs are unaffected by the gate: each stays one ordinary device, whole-GPU
    claims keep working, and a claim asking for a cpx partition finds no match. The
    cases for GPUs that can be partitioned are in test_dra_autopartition.py.

    Validates:
        - The driver rolls out healthy with the gate on
        - The node still advertises one whole-GPU device per GPU, with no partition devices
        - A whole-GPU claim is allocated and its Pod runs
        - A claim for a cpx device is not allocated
        - An amd.com/gpu Pod runs through the whole-GPU DeviceClass, whose selector also
          accepts a device with no computePartition

    Fixtures:
        dra_driver_values: Applies the gate to the installed chart and restores the defaults
        dra_driver_namespace: Namespace the claims and Pods are created in
        gpu_cluster: Testbed node list, used to find a node whose series cannot be partitioned
        images: Provides the driver release, for the gate's minimum

    kubectl equivalents:
        helm upgrade <release> <chart> -n <namespace> --reset-values \\
            --set featureGates.AutoPartition=true
        kubectl get resourceslices -o yaml
        kubectl get resourceclaims -n <namespace> -o yaml

    Expected outcome:
        The gate changes nothing for a GPU that cannot be partitioned
    """
    global Logger

    dra_util.skip_unless_dra_gate_supported("AutoPartition", dra_util.get_dra_driver_version(images))
    node = autopartition_util.first_non_partitionable_node(gpu_cluster)
    if node is None:
        pytest.skip("Every GPU series on this cluster can be partitioned")

    dra_driver_values({"featureGates.AutoPartition": "true"})
    autopartition_util.check_non_partitionable_gpu(environment, request, dra_driver_namespace, node)
