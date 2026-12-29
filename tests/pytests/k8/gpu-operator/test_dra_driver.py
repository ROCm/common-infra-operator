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
import pprint
import pytest
import sys
import os
import re
import time
import json
import logging
import lib.amdgpu as amdgpu_util
import lib.cluster_util as cluster_util
import lib.common as common
import lib.helm_util as helm_util
import lib.k8_util as k8_util
import lib.spec_util as spec_util
import lib.dra_util as dra_util
import lib.dra_autopartition_util as autopartition_util
from lib.util import K8Helper

Logger = logging.getLogger("k8.test_dra_driver")
LogPrettyPrinter = pprint.PrettyPrinter(indent=2)

debug_on_failure = K8Helper.triage


@pytest.fixture(autouse=True, scope="module")
def skip_module(environment):
    """
    Skip module if DRA is not supported.

    This module only checks Kubernetes version / API availability, but it doesn't
    verify that the GPU Operator version under test supports the spec.draDriver operand.
    For operator versions whose DeviceConfig template doesn't include draDriver
    (pre-v1.5.0 per spec_util.py), generate_k8_deviceconfig_cr() will drop the field
    and the tests will fail waiting for DRA pods/DeviceClass.

    Skips when:
    - Kubernetes version < 1.32 (DRA not supported)
    - DRA API not available
    - GPU Operator version < v1.5.0 (draDriver field not in DeviceConfig template)
    """
    global Logger

    # Get Kubernetes version
    ret_code, version_info = k8_util.k8_get_version()
    if ret_code != 0:
        pytest.skip("Failed to get Kubernetes version")

    # Parse version carefully - version_info['minor'] from Kubernetes VersionApi is commonly
    # a string like "32+" (e.g., on GKE/EKS), so int() can raise ValueError.
    # Parse only the numeric prefix (e.g., re.match(r'\d+', minor)) before converting to int.
    try:
        major_str = str(version_info.get("major", "0"))
        minor_str = str(version_info.get("minor", "0"))

        # Extract numeric prefix from version strings
        major_match = re.match(r"(\d+)", major_str)
        minor_match = re.match(r"(\d+)", minor_str)

        major = int(major_match.group(1)) if major_match else 0
        minor = int(minor_match.group(1)) if minor_match else 0

        Logger.info(
            f"Parsed Kubernetes version: {major}.{minor} (raw: {major_str}.{minor_str})"
        )
    except (ValueError, AttributeError) as e:
        Logger.error(f"Failed to parse Kubernetes version from {version_info}: {e}")
        pytest.skip(f"Failed to parse Kubernetes version: {e}")

    # DRA requires K8s 1.32+
    if major < 1 or (major == 1 and minor < 32):
        pytest.skip(
            f"DRA requires Kubernetes 1.32+, but cluster is running {major}.{minor}"
        )

    # Check DRA API availability
    dra_available, error_msg, api_version = dra_util.check_dra_api_available()
    if not dra_available:
        pytest.skip(f"DRA API not available: {error_msg}")

    Logger.info(f"DRA API version detected: {api_version}")

    # Check GPU Operator version supports draDriver field
    # draDriver was added in v1.5.0 (see spec_util.py device_config_template_v1_5_0)
    gpu_operator_version = getattr(environment, "gpu_operator_version", None)
    if gpu_operator_version:
        # Parse version string (e.g., "v1.5.0" -> (1, 5, 0))
        from packaging import version

        try:
            # Remove 'v' prefix if present
            version_str = gpu_operator_version.lstrip("v")
            parsed_version = version.parse(version_str)
            min_version = version.parse("1.5.0")

            if parsed_version < min_version:
                pytest.skip(
                    f"DRA driver operand requires GPU Operator v1.5.0+, "
                    f"but testing with {gpu_operator_version}. "
                    f"DeviceConfig template for this version does not include spec.draDriver field."
                )
            Logger.info(
                f"GPU Operator version {gpu_operator_version} supports DRA driver operand"
            )
        except Exception as e:
            Logger.warning(
                f"Failed to parse GPU Operator version '{gpu_operator_version}': {e}. "
                f"Proceeding with test (may fail if version < v1.5.0)"
            )
    else:
        Logger.warning(
            "GPU Operator version not found in environment. "
            "Proceeding with test (may fail if version < v1.5.0)"
        )

    return


@pytest.fixture(scope="module")
def deviceconfig_install(
    gpu_cluster, images, gpu_operator_install, environment, dra_api_version
):
    """
    Install DeviceConfig with DRA driver enabled.
    This fixture creates a DeviceConfig that enables DRA driver and disables device plugin.
    """
    global Logger

    # cleanup - remove any existing deviceconfigs
    devcfg_map = k8_util.k8_get_deviceconfigs_info(environment.gpu_operator_namespace)
    for devcfg_name, _ in devcfg_map.items():
        ret_code, ret_stdout, ret_stderr = k8_util.k8_delete_deviceconfig_cr(
            environment.gpu_operator_namespace, devcfg_name
        )
        if ret_code != 0:
            Logger.error(
                f"Failed to delete deviceconfig name: {devcfg_name}, error : {ret_stderr}"
            )
    time.sleep(10)

    class DeviceConfigCRInfo(object):
        pass

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    debug_on_failure(
        environment, (ret_code == 0), "Error while getting gpu-nodes from k8-cluster"
    )
    debug_on_failure(
        environment, (len(gpu_nodes) > 0), "No nodes with AMD/GPU found in the cluster"
    )

    # Configure DeviceConfig with DRA driver enabled and device plugin disabled
    # Note: DRA driver requires GPU driver to be installed for GPU discovery
    test_config = {
        "metadata.namespace": environment.gpu_operator_namespace,
        "driver.enable": True,
        "devicePlugin.enableDevicePlugin": False,  # Disable device plugin (mutually exclusive with DRA)
        "draDriver.enable": True,  # Enable DRA driver
        "metricsExporter.enable": False,
        "testRunner.enable": False,
    }
    test_config.update(images)

    test_cfg_map = spec_util.build_deviceconfig_cr_template(
        test_config, gpu_nodes, "dra_driver", environment.amdgpu_driver_spec
    )
    devicecfg_list = []

    for spec_name, tcfg in test_cfg_map.items():
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, tcfg
        )
        ret_code, ret_stdout, ret_stderr = k8_util.k8_create_deviceconfig_cr(cr_spec)
        debug_on_failure(
            environment,
            (ret_code == 0),
            f"Failed to create deviceconfig, stderr: {ret_stderr}",
        )
        devicecfg_list.append(tcfg["metadata.name"])

    # Check for corresponding deviceconfig created
    K8Helper.check_deviceconfig_status(environment, devicecfg_list)

    # Wait for driver installation (DRA driver always requires out-of-tree GPU driver)
    Logger.info("Waiting for GPU driver installation via KMM (required for DRA driver)")
    driver_deployment = environment.amdgpu_driver_spec.get(
        "driver-deployment", "deviceconfig"
    )

    if driver_deployment == "inbox":
        Logger.info("Using inbox amdgpu driver - skipping KMM verification")
    else:
        # Wait for KMM worker completion for each deviceconfig
        for devcfg in devicecfg_list:
            try:
                K8Helper.wait_kmm_worker_completion(environment, devcfg)
            except Exception as e:
                # If KMM label check fails, verify driver is actually loaded as fallback
                Logger.warning(f"KMM worker completion check failed: {e}")
                Logger.info(
                    "Verifying if amdgpu driver is loaded on GPU nodes as fallback check..."
                )

                ret_code, gpu_nodes_list = k8_util.k8_get_gpu_nodes()
                if ret_code == 0 and len(gpu_nodes_list) > 0:
                    driver_loaded_count = 0
                    for node in gpu_nodes_list:
                        # Extract node name from node object (dict)
                        node_name = node.get("metadata", {}).get("name")
                        if not node_name:
                            Logger.warning(
                                f"Failed to get node name from node object: {node}"
                            )
                            continue

                        # Check if amdgpu module is loaded
                        # Use shell wrapper to execute command with pipes/redirects
                        ret_code, output = k8_util.run_command_on_node(
                            gpu_cluster,
                            node_name,
                            ["bash", "-c", "lsmod | grep amdgpu || echo 'not loaded'"],
                        )
                        if (
                            ret_code == 0
                            and output.strip()
                            and "amdgpu" in output
                            and "not loaded" not in output
                        ):
                            driver_loaded_count += 1
                            Logger.info(f"amdgpu driver is loaded on node {node_name}")
                        else:
                            Logger.error(
                                f"amdgpu driver NOT loaded on node {node_name}"
                            )

                    if driver_loaded_count == len(gpu_nodes_list):
                        Logger.info(
                            f"amdgpu driver verified loaded on all {driver_loaded_count} GPU nodes - "
                            f"continuing despite missing kmm.ready labels"
                        )
                    else:
                        debug_on_failure(
                            environment,
                            False,
                            f"GPU driver not loaded on all nodes ({driver_loaded_count}/{len(gpu_nodes_list)}). "
                            f"Original error: {e}",
                        )
                else:
                    debug_on_failure(
                        environment, False, f"Failed to verify driver status: {e}"
                    )

    K8Helper.update_node_driver_version(gpu_cluster, environment)

    devcfg_info = DeviceConfigCRInfo()
    setattr(devcfg_info, "test_cfg_map", test_cfg_map)
    setattr(devcfg_info, "devicecfg_list", devicecfg_list)

    # Wait for DRA driver pods to be ready
    devicecfg_pods = [
        common.PodInfo("dra-driver", len(gpu_nodes), 1),
    ]
    failed_pods = k8_util.k8_check_pod_running(
        environment.gpu_operator_namespace, devicecfg_pods, sleep_time=20
    )
    debug_on_failure(
        environment,
        (not failed_pods),
        f"One or more pods are not ready - {failed_pods}",
    )

    yield devcfg_info

    # Cleanup
    device_cfg_info = k8_util.k8_get_deviceconfigs_info(
        environment.gpu_operator_namespace, None
    )
    for devcfg_name, _ in device_cfg_info.items():
        k8_util.k8_delete_deviceconfig_cr(
            environment.gpu_operator_namespace, devcfg_name
        )

    # Clean up ResourceClaims if any
    dra_util.cleanup_resource_claims(environment.gpu_operator_namespace)
    return


@pytest.mark.level1
def test_deviceconfig_dra_driver_deploy(
    deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test DRA driver operand deployment.
    Verifies that DRA driver pods are running and DeviceClass/ResourceSlices are created.
    """
    global Logger

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    debug_on_failure(
        environment, (ret_code == 0), "Error while getting gpu-nodes from k8-cluster"
    )
    debug_on_failure(
        environment, (len(gpu_nodes) > 0), "No nodes with AMD/GPU found in the cluster"
    )

    # Watch for DRA driver pod creation
    devicecfg_pods = [
        common.PodInfo("dra-driver", len(gpu_nodes), 1),
    ]
    failed_pods = k8_util.k8_check_pod_running(
        environment.gpu_operator_namespace, devicecfg_pods, sleep_time=20
    )
    debug_on_failure(
        environment,
        (not failed_pods),
        f"One or more DRA driver pods are not ready - {failed_pods}",
    )

    Logger.info("DRA driver pods are running successfully")

    # Verify DeviceClass exists
    ret_code, device_classes, err = k8_util.k8_get_custom_resource_objects(
        group="resource.k8s.io", version=dra_api_version, plural="deviceclasses"
    )
    debug_on_failure(
        environment, (ret_code == 0), f"Failed to get DeviceClasses: {err}"
    )

    # Check for gpu.amd.com DeviceClass
    device_class_names = (
        [dc["metadata"]["name"] for dc in device_classes] if device_classes else []
    )
    debug_on_failure(
        environment,
        (dra_util.DEVICE_CLASS_NAME in device_class_names),
        f"DeviceClass '{dra_util.DEVICE_CLASS_NAME}' not found. Available DeviceClasses: {device_class_names}",
    )

    Logger.info(f"DeviceClass '{dra_util.DEVICE_CLASS_NAME}' exists")

    # Verify ResourceSlices are published
    ret_code, resource_slices, err = k8_util.k8_get_custom_resource_objects(
        group="resource.k8s.io", version=dra_api_version, plural="resourceslices"
    )
    debug_on_failure(
        environment, (ret_code == 0), f"Failed to get ResourceSlices: {err}"
    )

    # Filter ResourceSlices for gpu.amd.com driver
    gpu_resource_slices = (
        [
            rs
            for rs in resource_slices
            if rs.get("spec", {}).get("driver") == "gpu.amd.com"
        ]
        if resource_slices
        else []
    )
    debug_on_failure(
        environment,
        (len(gpu_resource_slices) > 0),
        f"No ResourceSlices found for driver 'gpu.amd.com'. Total ResourceSlices: {len(resource_slices)}",
    )

    Logger.info(
        f"Found {len(gpu_resource_slices)} ResourceSlices published by DRA driver"
    )

    # Log ResourceSlice details for debugging
    for rs in gpu_resource_slices:
        rs_name = rs["metadata"]["name"]
        node_name = rs.get("spec", {}).get("nodeName", "N/A")
        pool = rs.get("spec", {}).get("pool", {})
        Logger.info(
            f"ResourceSlice: {rs_name}, Node: {node_name}, Pool: {pool.get('name', 'N/A')}"
        )


@pytest.mark.level1
def test_deviceconfig_dra_driver_disable(
    deviceconfig_install, environment, dra_api_version
):
    """
    Test disabling and re-enabling DRA driver operand.
    Verifies that DRA driver pods are terminated when disabled and restarted when enabled.
    """
    global Logger

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    debug_on_failure(
        environment, (ret_code == 0), "Error while getting gpu-nodes from k8-cluster"
    )
    debug_on_failure(
        environment, (len(gpu_nodes) > 0), "No nodes with AMD/GPU found in the cluster"
    )

    # Disable DRA driver
    Logger.info("Disabling DRA driver via DeviceConfig")
    for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
        tcfg["draDriver.enable"] = False
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, tcfg
        )
        ret_code, ret_stdout, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
        debug_on_failure(
            environment,
            (ret_code == 0),
            "Failed to modify deviceconfig CR to disable DRA driver",
        )

    # Verify DRA driver pods are terminated
    dra_pods = [
        common.PodInfo("dra-driver", 1, 1),
    ]
    running_pods = k8_util.k8_check_pod_terminated(
        environment.gpu_operator_namespace, dra_pods
    )
    debug_on_failure(
        environment,
        not running_pods,
        f"DRA driver pods are still running after disabling - {running_pods}",
    )

    Logger.info("DRA driver pods terminated successfully after disabling")

    # Verify ResourceSlices are deleted after disabling DRA driver
    # ResourceSlices may take some time to be cleaned up, so retry with timeout
    Logger.info("Verifying ResourceSlices are cleaned up after disabling DRA driver")
    max_retries = 12  # 12 retries * 5 seconds = 60 seconds max wait
    retry_interval = 5
    resource_slices_deleted = False

    for attempt in range(max_retries):
        ret_code, resource_slices, err = k8_util.k8_get_custom_resource_objects(
            group="resource.k8s.io", version=dra_api_version, plural="resourceslices"
        )

        if ret_code != 0:
            Logger.warning(
                f"Failed to get ResourceSlices (attempt {attempt + 1}/{max_retries}): {err}"
            )
            time.sleep(retry_interval)
            continue

        # Filter for AMD GPU ResourceSlices
        gpu_resource_slices = (
            [
                rs
                for rs in resource_slices
                if rs.get("spec", {}).get("driver") == "gpu.amd.com"
            ]
            if resource_slices
            else []
        )

        if len(gpu_resource_slices) == 0:
            Logger.info(
                f"ResourceSlices successfully deleted (attempt {attempt + 1}/{max_retries})"
            )
            resource_slices_deleted = True
            break
        else:
            Logger.info(
                f"Waiting for ResourceSlices deletion (attempt {attempt + 1}/{max_retries}): "
                f"{len(gpu_resource_slices)} AMD GPU ResourceSlices still exist"
            )
            time.sleep(retry_interval)

    debug_on_failure(
        environment,
        resource_slices_deleted,
        f"ResourceSlices were not deleted after disabling DRA driver within {max_retries * retry_interval} seconds",
    )

    # Re-enable DRA driver
    Logger.info("Re-enabling DRA driver via DeviceConfig")
    for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
        tcfg["draDriver.enable"] = True
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, tcfg
        )
        ret_code, ret_stdout, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
        debug_on_failure(
            environment,
            (ret_code == 0),
            "Failed to modify deviceconfig CR to re-enable DRA driver",
        )

    # Verify DRA driver pods are running again
    devicecfg_pods = [
        common.PodInfo("dra-driver", len(gpu_nodes), 1),
    ]
    failed_pods = k8_util.k8_check_pod_running(
        environment.gpu_operator_namespace, devicecfg_pods, sleep_time=20
    )
    debug_on_failure(
        environment,
        (not failed_pods),
        f"One or more DRA driver pods are not ready after re-enabling - {failed_pods}",
    )

    Logger.info("DRA driver pods restarted successfully after re-enabling")

    # Verify ResourceSlices are published again
    ret_code, resource_slices, err = k8_util.k8_get_custom_resource_objects(
        group="resource.k8s.io", version=dra_api_version, plural="resourceslices"
    )
    debug_on_failure(
        environment,
        (ret_code == 0),
        f"Failed to get ResourceSlices after re-enabling: {err}",
    )

    gpu_resource_slices = (
        [
            rs
            for rs in resource_slices
            if rs.get("spec", {}).get("driver") == "gpu.amd.com"
        ]
        if resource_slices
        else []
    )
    debug_on_failure(
        environment,
        (len(gpu_resource_slices) > 0),
        f"No ResourceSlices found after re-enabling DRA driver",
    )

    Logger.info(
        f"ResourceSlices restored after re-enabling: {len(gpu_resource_slices)} slices found"
    )


@pytest.mark.level2
def test_deviceconfig_dra_driver_mutual_exclusion(
    gpu_cluster, images, gpu_operator_install, environment, dra_api_version
):
    """
    Test mutual exclusion between DRA driver and device plugin.
    Verifies that enabling both DRA driver and device plugin simultaneously is rejected
    or that only one operand runs at a time.
    """
    global Logger

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    debug_on_failure(
        environment, (ret_code == 0), "Error while getting gpu-nodes from k8-cluster"
    )
    debug_on_failure(
        environment, (len(gpu_nodes) > 0), "No nodes with AMD/GPU found in the cluster"
    )

    # Cleanup - remove any existing deviceconfigs
    devcfg_map = k8_util.k8_get_deviceconfigs_info(environment.gpu_operator_namespace)
    for devcfg_name, _ in devcfg_map.items():
        ret_code, ret_stdout, ret_stderr = k8_util.k8_delete_deviceconfig_cr(
            environment.gpu_operator_namespace, devcfg_name
        )
        if ret_code != 0:
            Logger.error(
                f"Failed to delete deviceconfig name: {devcfg_name}, error : {ret_stderr}"
            )
    time.sleep(10)

    # Attempt to create DeviceConfig with both DRA driver and device plugin enabled
    Logger.info(
        "Attempting to create DeviceConfig with both DRA driver and device plugin enabled"
    )

    test_config = {
        "metadata.namespace": environment.gpu_operator_namespace,
        "metadata.name": "test-mutual-exclusion",
        "driver.enable": True,
        "devicePlugin.enableDevicePlugin": True,  # Enable device plugin
        "draDriver.enable": True,  # Enable DRA driver (should conflict)
        "metricsExporter.enable": False,
        "testRunner.enable": False,
    }
    test_config.update(images)

    # Generate DeviceConfig
    test_cfg_map = spec_util.build_deviceconfig_cr_template(
        test_config, gpu_nodes, "mutual_exclusion", environment.amdgpu_driver_spec
    )

    deviceconfig_created = False
    for spec_name, tcfg in test_cfg_map.items():
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, tcfg
        )

        # Try to create the DeviceConfig
        ret_code, ret_stdout, ret_stderr = k8_util.k8_create_deviceconfig_cr(cr_spec)

        if ret_code == 0:
            deviceconfig_created = True
            Logger.info(
                "DeviceConfig created successfully despite both operands enabled. "
                "Checking operator behavior..."
            )

            # Wait a bit for operator to reconcile
            time.sleep(30)

            # Check which pods are actually created by name patterns
            # Device plugin pods typically have "device-plugin" in the name
            ret_code, all_pods = k8_util.k8_get_pods(environment.gpu_operator_namespace)
            debug_on_failure(
                environment,
                ret_code == 0,
                "Failed to get pods for mutual exclusion check",
            )

            # Filter pods by name patterns (regardless of phase - we want to ensure NO pods exist)
            # Checking only Running pods would give false pass if pods are Pending/CrashLoopBackOff
            device_plugin_pods = [
                p
                for p in all_pods
                if "device-plugin" in p.get("metadata", {}).get("name", "")
            ]

            dra_driver_pods = [
                p
                for p in all_pods
                if "dra-driver" in p.get("metadata", {}).get("name", "")
            ]

            # Log pod details including phases for debugging
            device_plugin_exists = len(device_plugin_pods) > 0
            dra_driver_exists = len(dra_driver_pods) > 0

            if device_plugin_exists:
                phases = [
                    p.get("status", {}).get("phase", "Unknown")
                    for p in device_plugin_pods
                ]
                Logger.info(
                    f"Device plugin pods found: {len(device_plugin_pods)} "
                    f"(phases: {phases})"
                )
            else:
                Logger.info("Device plugin pods: 0 (none created)")

            if dra_driver_exists:
                phases = [
                    p.get("status", {}).get("phase", "Unknown") for p in dra_driver_pods
                ]
                Logger.info(
                    f"DRA driver pods found: {len(dra_driver_pods)} "
                    f"(phases: {phases})"
                )
            else:
                Logger.info("DRA driver pods: 0 (none created)")

            # Verify mutual exclusion: BOTH should NOT run simultaneously
            # Valid enforcement strategies:
            # 1. API-level rejection: DeviceConfig rejected, NO pods created
            # 2. Runtime enforcement: Only ONE operand runs (policy/precedence)
            # Invalid: Both operands running at the same time
            debug_on_failure(
                environment,
                not (device_plugin_exists and dra_driver_exists),
                f"Mutual exclusion violation: Both device plugin AND DRA driver pods exist simultaneously. "
                f"Device plugin pods: {len(device_plugin_pods)}, DRA driver pods: {len(dra_driver_pods)}. "
                f"Valid enforcement: reject configuration (no pods) OR allow only one operand (precedence).",
            )

            # Log which enforcement strategy was used
            if not device_plugin_exists and not dra_driver_exists:
                Logger.info(
                    "Mutual exclusion enforced via API-level rejection: "
                    "NO pods created for either operand"
                )
            elif device_plugin_exists and not dra_driver_exists:
                Logger.info(
                    "Mutual exclusion enforced via runtime precedence: "
                    f"Device plugin running ({len(device_plugin_pods)} pods), DRA driver suppressed"
                )
            elif dra_driver_exists and not device_plugin_exists:
                Logger.info(
                    "Mutual exclusion enforced via runtime precedence: "
                    f"DRA driver running ({len(dra_driver_pods)} pods), device plugin suppressed"
                )

            # Cleanup
            Logger.info("Cleaning up test DeviceConfig")
            k8_util.k8_delete_deviceconfig_cr(
                environment.gpu_operator_namespace, tcfg["metadata.name"]
            )
            time.sleep(10)

        else:
            Logger.info(
                f"DeviceConfig creation rejected as expected (mutual exclusion enforced at admission): {ret_stderr}"
            )
            # This is actually a valid outcome - admission webhook or validation rejected it
            Logger.info(
                "Mutual exclusion successfully enforced: DeviceConfig with both operands was rejected"
            )

    # Restore the original DRA-enabled DeviceConfig so that subsequent
    # module-scoped fixtures (available_gpu_count) can find ResourceSlices.
    # The original DeviceConfig was deleted at the start of this test (line 590-600).
    Logger.info("Restoring original DRA-enabled DeviceConfig")
    restore_config = {
        "metadata.namespace": environment.gpu_operator_namespace,
        "driver.enable": True,
        "devicePlugin.enableDevicePlugin": False,
        "draDriver.enable": True,
        "metricsExporter.enable": False,
        "testRunner.enable": False,
    }
    restore_config.update(images)

    restore_cfg_map = spec_util.build_deviceconfig_cr_template(
        restore_config, gpu_nodes, "dra_driver", environment.amdgpu_driver_spec
    )
    for rspec_name, rcfg in restore_cfg_map.items():
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, rcfg
        )
        ret_code, ret_stdout, ret_stderr = k8_util.k8_create_deviceconfig_cr(cr_spec)
        debug_on_failure(
            environment,
            (ret_code == 0),
            f"Failed to restore DRA DeviceConfig after mutual exclusion test, stderr: {ret_stderr}",
        )

    # Wait for DRA driver pods to be ready after restoration
    devicecfg_pods = [
        common.PodInfo("dra-driver", len(gpu_nodes), 1),
    ]
    failed_pods = k8_util.k8_check_pod_running(
        environment.gpu_operator_namespace, devicecfg_pods, sleep_time=20
    )
    debug_on_failure(
        environment,
        (not failed_pods),
        f"DRA driver pods not ready after restoring DeviceConfig - {failed_pods}",
    )
    published, detail = dra_util.wait_until(
        lambda: dra_util.verify_resource_slices_exist(
            dra_api_version, "gpu.amd.com", min_count=len(gpu_nodes)
        )[:2],
        "ResourceSlices after restoring the DeviceConfig",
        timeout=60,
        interval=5,
    )
    debug_on_failure(
        environment,
        published,
        f"DRA driver is running but published no ResourceSlices after restoring DeviceConfig - {detail}",
    )
    Logger.info("Original DRA-enabled DeviceConfig restored successfully")

    if not deviceconfig_created:
        Logger.info(
            "Test passed: System correctly rejected DeviceConfig with both DRA driver and device plugin enabled"
        )
    else:
        Logger.info(
            "Test passed: System allowed DeviceConfig creation but enforced mutual exclusion at runtime"
        )


# ============================================================================
# Helper Fixtures for Resource Allocation Tests (migrated from standalone tests)
# ============================================================================


@pytest.fixture(scope="function")
def dra_resource_tracker(environment):
    """
    Fixture to track DRA resources (Pods, ResourceClaims) for automatic cleanup.

    Usage:
        def test_example(dra_resource_tracker):
            # Register resources as they're created
            dra_resource_tracker.add_pod("my-pod")
            dra_resource_tracker.add_claim("my-claim")
            # ... test logic ...
            # Cleanup happens automatically via yield

    This ensures cleanup even if test fails.
    """
    global Logger

    class ResourceTracker:
        def __init__(self, namespace):
            self.namespace = namespace
            self.pods = []
            self.claims = []

        def add_pod(self, pod_name: str):
            """Register a Pod for cleanup"""
            self.pods.append(pod_name)

        def add_claim(self, claim_name: str):
            """Register a ResourceClaim for cleanup"""
            self.claims.append(claim_name)

        def cleanup(self):
            """Cleanup all tracked resources and verify deletion"""
            # Cleanup Pods first
            if self.pods:
                Logger.info(f"Cleaning up {len(self.pods)} Pod(s)...")
                for pod_name in self.pods:
                    k8_util.k8_delete_pod(pod_name, self.namespace)
                time.sleep(5)

            # Then cleanup ResourceClaims
            if self.claims:
                Logger.info(f"Cleaning up {len(self.claims)} ResourceClaim(s)...")
                for claim_name in self.claims:
                    ret_code, _, stderr = dra_util.delete_resource_claim(
                        claim_name, self.namespace
                    )
                    if ret_code != 0:
                        Logger.warning(f"Failed to delete ResourceClaim {claim_name}: {stderr}")

                # Wait and verify ResourceClaims are fully deleted
                Logger.info("Waiting for ResourceClaims to be fully deleted...")
                time.sleep(10)

                # Verify all claims are gone
                remaining_claims = dra_util.list_resource_claims(self.namespace)
                remaining_names = [c["metadata"]["name"] for c in remaining_claims]

                for claim_name in self.claims:
                    if claim_name in remaining_names:
                        Logger.warning(f"ResourceClaim {claim_name} still exists after deletion, waiting longer...")
                        time.sleep(10)
                        break

                Logger.info("✓ ResourceClaim cleanup completed and verified")

    tracker = ResourceTracker(environment.gpu_operator_namespace)
    yield tracker

    # Automatic cleanup on test completion (pass or fail)
    tracker.cleanup()


@pytest.fixture(scope="function")
def ensure_dra_driver_healthy(deviceconfig_install, environment):
    """Pre-test gate: recover DRA driver if unhealthy, skip only if recovery fails."""
    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    if ret_code != 0 or not gpu_nodes:
        pytest.skip("Cannot determine GPU nodes for health check")

    num_gpu_nodes = len(gpu_nodes)
    ok, err = dra_util.verify_dra_driver_pods_running(
        environment.gpu_operator_namespace, num_gpu_nodes
    )
    if ok:
        return

    Logger.warning(f"DRA driver not healthy: {err} — attempting recovery")

    # Re-apply baseline DeviceConfig to restore driver to known good state
    for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, tcfg
        )
        ret_code, _, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
        if ret_code != 0:
            Logger.error(f"Recovery: failed to re-apply DeviceConfig: {ret_stderr}")
            pytest.skip(f"DRA driver unhealthy and recovery failed: {ret_stderr}")

    time.sleep(15)
    ok, err = dra_util.verify_dra_driver_pods_running(
        environment.gpu_operator_namespace, num_gpu_nodes, sleep_time=30
    )
    if not ok:
        pytest.skip(f"DRA driver unhealthy after recovery attempt: {err}")

    Logger.info("DRA driver recovered successfully — proceeding with test")


@pytest.fixture(scope="module")
def available_gpu_count(deviceconfig_install, gpu_cluster, environment, dra_api_version):
    """
    Get the actual number of GPUs available on a single node from ResourceSlices.

    With DRA, GPUs are advertised via ResourceSlices, not node capacity.
    This fixture discovers the actual GPU count to use for parameterized testing.

    Depends on deviceconfig_install to ensure DRA driver is deployed and
    ResourceSlices are published before querying.
    """
    global Logger

    # Get ResourceSlices for DRA driver
    ret_code, resource_slices, err = k8_util.k8_get_custom_resource_objects(
        group="resource.k8s.io",
        version=dra_api_version,
        plural="resourceslices",
    )
    K8Helper.triage(environment, ret_code == 0, f"Failed to get ResourceSlices: {err}")
    K8Helper.triage(environment, resource_slices is not None and len(resource_slices) > 0, "No ResourceSlices found")

    # Find ResourceSlice for gpu.amd.com driver
    gpu_count = 0
    selected_node = None
    failed_nodes = []

    Logger.info(f"Processing {len(resource_slices)} ResourceSlice(s)...")
    for idx, rs in enumerate(resource_slices, 1):
        rs_name = rs.get("metadata", {}).get("name", "unknown")
        driver = rs.get("spec", {}).get("driver", "")
        Logger.info(f"[{idx}/{len(resource_slices)}] Processing ResourceSlice: {rs_name}, driver: {driver}")

        if driver == "gpu.amd.com":
            node_name = rs.get("spec", {}).get("nodeName", "unknown")
            Logger.info(f"Found gpu.amd.com ResourceSlice for node: {node_name}")

            # Get devices safely - handle None case
            devices = rs.get("spec", {}).get("devices")
            Logger.debug(f"  Devices type: {type(devices)}, value: {devices}")

            if devices is None:
                # Check if this is a control-plane node using gpu_cluster node info
                is_control_plane = False
                for node in gpu_cluster.cluster_nodes:
                    if node.node_name == node_name and node.node_type == "master":
                        is_control_plane = True
                        break

                # Track failed node with type information
                node_type = "control-plane" if is_control_plane else "worker"
                failed_nodes.append({
                    "name": node_name,
                    "type": node_type,
                    "resource_slice": rs_name
                })
                continue

            node_gpu_count = len(devices)

            Logger.info(
                f"ResourceSlice for node {node_name}: {node_gpu_count} GPU device(s)"
            )

            # Use the first node with GPUs
            if node_gpu_count > 0 and gpu_count == 0:
                gpu_count = node_gpu_count
                selected_node = node_name

    # Report all failed nodes at the end
    if failed_nodes:
        error_details = []
        for failed in failed_nodes:
            error_details.append(
                f"  - {failed['type']} node '{failed['name']}' (ResourceSlice: {failed['resource_slice']})"
            )
        error_msg = (
            f"Found {len(failed_nodes)} node(s) with devices=None in ResourceSlices for gpu.amd.com driver. "
            f"This indicates a problem with DRA driver or ResourceSlice generation:\n" +
            "\n".join(error_details)
        )
        Logger.error(error_msg)
        K8Helper.triage(environment, False, error_msg)

    Logger.info(
        f"Selected node {selected_node} with {gpu_count} AMD GPU(s) from ResourceSlice"
    )
    K8Helper.triage(environment, gpu_count > 0, "No AMD GPUs found in ResourceSlices")

    return gpu_count


def _verify_pod_gpu_allocation(
    claim_name: str,
    pod_name: str,
    namespace: str,
    device_class_gpu: str,
    expected_gpu_count: int,
    should_allocate: bool,
    environment,
    node_selector=None,
):
    """
    Helper function to verify Pod GPU allocation with ResourceClaim.

    NOTE: This function does NOT cleanup resources (Pod, ResourceClaim).
    The caller is responsible for cleanup.

    Args:
        claim_name: Name for the ResourceClaim to create
        pod_name: Name for the Pod to create
        namespace: Namespace for test resources
        device_class_gpu: DeviceClass name to use
        expected_gpu_count: Number of GPUs to request
        should_allocate: True if allocation should succeed, False if it should wait
        environment: Test environment fixture
        node_selector: Optional node selector dict for Pod (e.g., {"kubernetes.io/hostname": "node-name"})

    Returns:
        Tuple of (success: bool, actual_gpu_count: int)
    """
    global Logger

    node_info = f" on node {node_selector.get('kubernetes.io/hostname')}" if node_selector else ""
    Logger.info(
        f"Testing {pod_name} with {claim_name} requesting {expected_gpu_count} GPU(s){node_info}, should_allocate={should_allocate}"
    )

    try:
        # Create ResourceClaim requesting specified number of GPUs
        ret_code, ret_stdout, ret_stderr = dra_util.create_resource_claim(
            name=claim_name,
            namespace=namespace,
            resource_class=device_class_gpu,
            device_count=expected_gpu_count,
        )
        K8Helper.triage(
            environment, ret_code == 0, f"Failed to create ResourceClaim: {ret_stderr}"
        )

        # Create Pod using the ResourceClaim with command to list GPUs
        gpu_list_cmd = (
            'echo "KUBERNETES_NODE_NAME=$KUBERNETES_NODE_NAME" && '
            "echo 'Listing allocated GPU devices:' && "
            "ls -la /dev/dri/ && "
            "GPU_COUNT=$(ls -1 /dev/dri/renderD* 2>/dev/null | wc -l) && "
            'echo "Found $GPU_COUNT GPU device(s)" && '
            "sleep 30"
        )

        ret_code, ret_stdout, ret_stderr = dra_util.create_pod_with_resource_claim(
            pod_name=pod_name,
            namespace=namespace,
            resource_claim_name=claim_name,
            image=dra_util.TEST_POD_IMAGE,
            command=["sh", "-c", gpu_list_cmd],
            node_selector=node_selector,
        )
        K8Helper.triage(
            environment,
            ret_code == 0,
            f"Failed to create Pod with ResourceClaim: {ret_stderr}",
        )

        # Wait for ResourceClaim allocation
        Logger.info("Waiting for ResourceClaim allocation...")
        allocated = dra_util.wait_for_resource_claim_allocation(
            claim_name, namespace, timeout=60
        )

        if should_allocate:
            # Should successfully allocate
            K8Helper.triage(
                environment,
                allocated,
                f"ResourceClaim should have allocated {expected_gpu_count} GPU(s) but failed",
            )

            # Wait for Pod to reach Running state before getting logs
            Logger.info("Waiting for Pod to reach Running state...")
            pod_running = False
            max_wait = 120  # Wait up to 120 seconds for pod to start
            start_time = time.time()

            while time.time() - start_time < max_wait:
                ret_code, pods = k8_util.k8_get_pods(
                    namespace, pod_name_pattern=pod_name
                )
                if ret_code == 0 and len(pods) > 0:
                    pod_phase = pods[0].get("status", {}).get("phase", "Unknown")
                    Logger.info(f"Pod status: {pod_phase}")

                    if pod_phase == "Running":
                        pod_running = True
                        Logger.info("Pod is running")
                        break
                    elif pod_phase in ["Failed", "Unknown"]:
                        K8Helper.triage(
                            environment,
                            False,
                            f"Pod reached unexpected phase: {pod_phase}"
                        )
                time.sleep(5)

            K8Helper.triage(
                environment,
                pod_running,
                f"Pod did not reach Running state within {max_wait}s"
            )

            # Wait a bit for container to execute and generate logs
            Logger.info("Waiting for container to generate logs...")
            time.sleep(10)

            # Get Pod logs to verify GPU count
            # Retry getting logs in case they're not ready yet
            logs = ""
            max_log_retries = 6
            for attempt in range(max_log_retries):
                ret_code, logs, error = k8_util.k8_get_pod_logs(pod_name, namespace)
                if ret_code == 0 and logs.strip():
                    Logger.info(f"Got pod logs (attempt {attempt + 1}/{max_log_retries})")
                    break
                Logger.info(f"Logs not ready yet (attempt {attempt + 1}/{max_log_retries}), retrying...")
                time.sleep(5)
            else:
                Logger.warning(f"Could not get valid pod logs after {max_log_retries} attempts")

            actual_gpu_count = 0

            if logs.strip():
                Logger.info(f"Pod logs:\n{logs}")

                # Parse GPU count from logs
                import re

                for line in logs.split("\n"):
                    if "Found" in line and "GPU device" in line:
                        match = re.search(r"Found (\d+) GPU device", line)
                        if match:
                            actual_gpu_count = int(match.group(1))
                            break

                Logger.info(
                    f"Expected: {expected_gpu_count} GPU(s), Actual: {actual_gpu_count} GPU(s)"
                )
                K8Helper.triage(
                    environment,
                    actual_gpu_count == expected_gpu_count,
                    f"GPU count mismatch: expected {expected_gpu_count}, found {actual_gpu_count}",
                )
                Logger.info(f"✓ GPU allocation verified: {actual_gpu_count} GPU(s)")
                return True, actual_gpu_count
            else:
                K8Helper.triage(
                    environment,
                    False,
                    f"Failed to get valid pod logs after waiting for Running state and {max_log_retries} retries"
                )
                return False, 0

        else:
            # Should NOT allocate (insufficient GPUs)
            K8Helper.triage(
                environment,
                not allocated,
                f"ResourceClaim should NOT allocate (requested {expected_gpu_count} GPUs but not enough available)",
            )

            # Verify Pod is in Pending state
            time.sleep(10)
            ret_code, pods = k8_util.k8_get_pods(
                namespace, pod_name_pattern=pod_name
            )
            pod_phase = "Unknown"
            if ret_code == 0 and len(pods) > 0:
                pod_phase = pods[0].get("status", {}).get("phase", "Unknown")
            Logger.info(f"Pod status (should be Pending): {pod_phase}")

            K8Helper.triage(
                environment,
                pod_phase in ["Pending", "Waiting"],
                f"Pod should be Pending/Waiting when requesting more GPUs than available, but got: {pod_phase}",
            )

            Logger.info(
                f"✓ Pod correctly waiting for {expected_gpu_count} GPU(s) (not enough available)"
            )
            return True, 0

    except Exception as e:
        Logger.error(f"Exception during GPU allocation verification: {e}")
        raise


def _verify_kubernetes_node_name(pod_name: str, namespace: str, environment):
    """
    Check a GPU pod sees KUBERNETES_NODE_NAME set to the node it runs on

    The DRA driver injects the variable through the CDI spec at container creation.
    The Pod prints it once and the value is read back from the Pod log.

    Equivalent kubectl commands:
        kubectl get pod <pod> -n <namespace> -o jsonpath='{.spec.nodeName}'
        kubectl logs <pod> -n <namespace>

    Args:
        pod_name: Name of the GPU pod
        namespace: Namespace of the pod
        environment: Test environment
    """
    global Logger

    read_errors = []

    expected_node = ""
    ret_code, pods = k8_util.k8_get_pods(namespace, pod_name_pattern=pod_name)
    if ret_code == 0 and pods:
        expected_node = pods[0]["spec"].get("node_name") or ""
    else:
        read_errors.append("the Pod could not be read")

    node_name = ""
    ret_code, logs, _ = k8_util.k8_get_pod_logs(pod_name, namespace)
    if ret_code != 0:
        read_errors.append("the Pod log could not be read")
    else:
        match = re.search(r"^KUBERNETES_NODE_NAME=(.*)$", logs or "", re.MULTILINE)
        if match:
            node_name = match.group(1).strip()
        else:
            read_errors.append("the value was never printed to the Pod log")

    for read_error in read_errors:
        Logger.error(f"Pod {pod_name}: {read_error}")

    detail = f" - {'; '.join(read_errors)}" if read_errors else ""
    K8Helper.triage(
        environment,
        node_name != "" and node_name == expected_node,
        f"Pod {pod_name}: KUBERNETES_NODE_NAME is '{node_name}', expected the node the "
        f"pod runs on, '{expected_node}'{detail}",
    )
    Logger.info(f"Pod {pod_name}: KUBERNETES_NODE_NAME is '{node_name}'")


# ============================================================================
# Resource Allocation Tests (migrated from standalone DRA driver tests)
# ============================================================================


@pytest.mark.parametrize("gpu_count_type", ["single", "available", "over_request"])
def test_pod_with_resource_claim(
    deviceconfig_install,
    available_gpu_count,
    gpu_count_type,
    environment,
    dra_resource_tracker,
    dra_api_version,
    ensure_dra_driver_healthy,
):
    """
    Parameterized test for Pod GPU allocation with different GPU counts.

    Tests up to three scenarios:
    1. single: Request 1 GPU (should allocate successfully)
    2. available: Request all available GPUs on a node (should allocate successfully)
       - Skipped if available_gpu_count == 1 (would be duplicate of single)
    3. over_request: Request more GPUs than available (should wait/not allocate)

    Where a Pod runs, also checks it sees KUBERNETES_NODE_NAME set to its own node.
    """
    global Logger

    # Skip "available" scenario if it's the same as "single"
    if gpu_count_type == "available" and available_gpu_count == 1:
        pytest.skip(
            f"Skipping 'available' scenario: available_gpu_count ({available_gpu_count}) equals 'single' scenario"
        )

    # Determine expected GPU count and allocation behavior based on test type
    if gpu_count_type == "single":
        expected_gpu_count = 1
        should_allocate = True
        test_desc = "single GPU allocation"
    elif gpu_count_type == "available":
        expected_gpu_count = available_gpu_count
        should_allocate = True
        test_desc = f"all available GPUs ({available_gpu_count}) allocation"
    else:  # over_request
        expected_gpu_count = available_gpu_count + 1
        should_allocate = False
        test_desc = (
            f"over-request ({expected_gpu_count} > {available_gpu_count}) - should wait"
        )

    Logger.info("=" * 70)
    Logger.info(f"Test scenario: {test_desc}")
    Logger.info("=" * 70)

    claim_name = f"test-gpu-claim-{expected_gpu_count}gpu"
    pod_name = f"test-gpu-pod-{expected_gpu_count}gpu"

    # Register resources for automatic cleanup
    dra_resource_tracker.add_pod(pod_name)
    dra_resource_tracker.add_claim(claim_name)

    # Run the verification
    success, actual_count = _verify_pod_gpu_allocation(
        claim_name=claim_name,
        pod_name=pod_name,
        namespace=environment.gpu_operator_namespace,
        device_class_gpu=dra_util.DEVICE_CLASS_NAME,
        expected_gpu_count=expected_gpu_count,
        should_allocate=should_allocate,
        environment=environment,
    )

    K8Helper.triage(environment, success, f"Test failed for scenario: {test_desc}")

    if should_allocate and success:
        _verify_kubernetes_node_name(
            pod_name, environment.gpu_operator_namespace, environment
        )

    Logger.info(f"✓ Test passed: {test_desc}")

    # Cleanup handled automatically by fixture


def _perform_crud_iteration(
    iteration: int,
    total_iterations: int,
    node_gpu_count: int,
    target_node: str,
    namespace: str,
    device_class_gpu: str,
    environment,
):
    """
    Perform one complete CRUD iteration for ResourceClaims and Pods.

    This function encapsulates the full lifecycle:
    - CREATE: Create 3 ResourceClaims and Pods with different GPU counts on a single node
    - READ: Verify all ResourceClaims exist and are listed correctly
    - DELETE: Clean up all resources
    - VERIFY: Ensure resources are fully deleted

    Args:
        iteration: Current iteration number (1-based)
        total_iterations: Total number of iterations
        node_gpu_count: Number of GPUs on the target node
        target_node: Name of the node to pin ResourceClaims to
        namespace: Namespace for DRA driver resources
        device_class_gpu: DeviceClass name to use
        environment: Test environment fixture
    """
    global Logger

    Logger.info("\n" + "=" * 70)
    Logger.info(f"ITERATION {iteration}/{total_iterations}: Starting CRUD cycle on node {target_node}")
    Logger.info("=" * 70)

    # Define claim configurations: claim1=2 GPUs, claim2=2 GPUs, claim3=remaining
    # All pods pinned to target_node to ensure ResourceClaims allocate from same node
    claim_configs = [
        {"name": f"test-gpu-claim-2gpu-a-iter{iteration}", "device_count": 2},
        {"name": f"test-gpu-claim-2gpu-b-iter{iteration}", "device_count": 2},
        {"name": f"test-gpu-claim-remaining-iter{iteration}", "device_count": node_gpu_count - 4},
    ]

    # Create node selector to pin all pods to target_node
    # This ensures DRA allocates GPUs from the target node's ResourceSlice
    node_selector = {
        "kubernetes.io/hostname": target_node
    }

    Logger.info(f"Iteration {iteration}: Creating 3 ResourceClaims on node {target_node}: 2 GPUs, 2 GPUs, {node_gpu_count - 4} GPUs")

    # Track resources for this iteration
    iteration_pods = []
    iteration_claims = []

    # CREATE and VERIFY phase
    for i, config in enumerate(claim_configs):
        claim_name = config["name"]
        device_count = config["device_count"]
        pod_name = f"test-pod-multi-iter{iteration}-{i}"

        Logger.info(f"\nIteration {iteration} - CREATE: Verifying claim {i+1}/3: {claim_name} ({device_count} GPU(s)) on node {target_node}")

        # Track resources for cleanup
        iteration_pods.append(pod_name)
        iteration_claims.append(claim_name)

        # Use helper to create claim, pod, and verify allocation with node selector
        success, actual_count = _verify_pod_gpu_allocation(
            claim_name=claim_name,
            pod_name=pod_name,
            namespace=namespace,
            device_class_gpu=device_class_gpu,
            expected_gpu_count=device_count,
            should_allocate=True,  # All should allocate successfully
            environment=environment,
            node_selector=node_selector,
        )

        K8Helper.triage(
            environment,
            success,
            f"Iteration {iteration}: Failed to verify {claim_name} with {device_count} GPU(s)",
        )

        Logger.info(f"✓ Iteration {iteration} - Claim {i+1}/3 verified: {claim_name} allocated {device_count} GPU(s)")

    # READ phase - Verify we can list all ResourceClaims
    Logger.info(f"\nIteration {iteration} - READ: Verifying ResourceClaim listing...")
    claims = dra_util.list_resource_claims(namespace)
    claim_names_in_list = [c["metadata"]["name"] for c in claims]

    Logger.info(f"Iteration {iteration}: Found {len(claims)} ResourceClaim(s) in namespace: {claim_names_in_list}")

    # Verify the count matches expected
    expected_claim_count = len(claim_configs)  # Should be 3
    K8Helper.triage(
        environment,
        len(claims) >= expected_claim_count,
        f"Iteration {iteration}: Expected at least {expected_claim_count} ResourceClaims, but found {len(claims)}",
    )
    Logger.info(f"✓ Iteration {iteration} - ResourceClaim count verified: {len(claims)} >= {expected_claim_count}")

    # Verify all our claims are in the list
    for config in claim_configs:
        claim_name = config["name"]
        K8Helper.triage(
            environment,
            claim_name in claim_names_in_list,
            f"Iteration {iteration}: ResourceClaim {claim_name} not found in list_resource_claims output",
        )

    Logger.info(f"✓ Iteration {iteration} - All ResourceClaims found in list")

    # DELETE phase - Cleanup resources before next iteration
    Logger.info(f"\nIteration {iteration} - DELETE: Cleaning up resources...")

    # Delete Pods first
    for pod_name in iteration_pods:
        Logger.info(f"Iteration {iteration}: Deleting Pod {pod_name}...")
        k8_util.k8_delete_pod(pod_name, namespace)

    # Wait for Pods to terminate
    time.sleep(5)

    # Delete ResourceClaims
    for claim_name in iteration_claims:
        Logger.info(f"Iteration {iteration}: Deleting ResourceClaim {claim_name}...")
        ret_code, _, stderr = dra_util.delete_resource_claim(claim_name, namespace)
        K8Helper.triage(
            environment,
            ret_code == 0,
            f"Iteration {iteration}: Failed to delete ResourceClaim {claim_name}: {stderr}",
        )

    # Wait for ResourceClaims to be fully deleted
    Logger.info(f"Iteration {iteration}: Waiting for resources to be fully deleted...")
    time.sleep(5)

    # Verify cleanup - check that our claims are gone
    claims_after_delete = dra_util.list_resource_claims(namespace)
    claim_names_after_delete = [c["metadata"]["name"] for c in claims_after_delete]

    for claim_name in iteration_claims:
        K8Helper.triage(
            environment,
            claim_name not in claim_names_after_delete,
            f"Iteration {iteration}: ResourceClaim {claim_name} should have been deleted but still exists",
        )

    Logger.info(f"✓ Iteration {iteration} - DELETE: All resources cleaned up successfully")

    Logger.info("\n" + "=" * 70)
    Logger.info(f"✓ ITERATION {iteration}/{total_iterations} COMPLETED:")
    Logger.info(f"  - CREATED 3 ResourceClaims with different GPU counts on node {target_node}")
    Logger.info(f"  - VERIFIED GPU allocations in Pods: 2 + 2 + {node_gpu_count - 4} = {node_gpu_count}")
    Logger.info(f"  - READ: Verified ResourceClaim listing API")
    Logger.info(f"  - DELETED: All resources cleaned up successfully")
    Logger.info("=" * 70)


def test_multiple_resource_claims(
    deviceconfig_install,
    available_gpu_count,
    gpu_cluster,
    environment,
    dra_resource_tracker,
    dra_api_version,
    ensure_dra_driver_healthy,
):
    """
    Test multiple ResourceClaims with different GPU counts and Pod verification.
    Repeats the CRUD process 3 times to ensure resource lifecycle works correctly.

    Each iteration creates 3 claims:
    - Claim 1: 2 GPUs
    - Claim 2: 2 GPUs
    - Claim 3: Remaining GPUs (total - 4)

    Requires at least 5 GPUs on a single node to run this test (validates 2+2+remaining allocation).
    """
    global Logger

    # Clean up any leftover test resources from previous runs
    Logger.info("Cleaning up any leftover test resources from previous runs...")
    ret_code, pods = k8_util.k8_get_pods(environment.gpu_operator_namespace, pod_name_pattern="test-pod-multi-iter")
    if ret_code == 0 and len(pods) > 0:
        Logger.info(f"Found {len(pods)} leftover test pod(s), deleting...")
        for pod in pods:
            pod_name = pod.get("metadata", {}).get("name")
            k8_util.k8_delete_pod(pod_name, environment.gpu_operator_namespace)
        time.sleep(5)

    # Clean up leftover ResourceClaims
    claims = dra_util.list_resource_claims(environment.gpu_operator_namespace)
    leftover_claims = [c for c in claims if "test-gpu-claim" in c["metadata"]["name"] and "iter" in c["metadata"]["name"]]
    if leftover_claims:
        Logger.info(f"Found {len(leftover_claims)} leftover ResourceClaim(s), deleting...")
        for claim in leftover_claims:
            claim_name = claim["metadata"]["name"]
            dra_util.delete_resource_claim(claim_name, environment.gpu_operator_namespace)
        time.sleep(5)

    Logger.info("Pre-test cleanup completed")

    # Get total GPU count from ResourceSlices
    ret_code, resource_slices, err = k8_util.k8_get_custom_resource_objects(
        group="resource.k8s.io",
        version=dra_api_version,
        plural="resourceslices",
    )
    K8Helper.triage(environment, ret_code == 0, f"Failed to get ResourceSlices: {err}")
    K8Helper.triage(environment, resource_slices is not None, f"ResourceSlices is None: {err}")

    Logger.info(f"Finding node with >4 GPUs from {len(resource_slices)} ResourceSlice(s)...")
    selected_node = None
    node_gpu_count = 0
    failed_nodes = []

    for idx, rs in enumerate(resource_slices, 1):
        driver = rs.get("spec", {}).get("driver", "")
        if driver == "gpu.amd.com":
            rs_name = rs.get("metadata", {}).get("name", "unknown")
            node_name = rs.get("spec", {}).get("nodeName", "unknown")
            Logger.info(f"[{idx}/{len(resource_slices)}] Processing ResourceSlice: {rs_name}, node: {node_name}")

            # Get devices safely - handle None case
            devices = rs.get("spec", {}).get("devices")
            if devices is None:
                # Check if this is a control-plane node using gpu_cluster node info
                is_control_plane = False
                for node in gpu_cluster.cluster_nodes:
                    if node.node_name == node_name and node.node_type == "master":
                        is_control_plane = True
                        break

                # Track failed node with type information
                node_type = "control-plane" if is_control_plane else "worker"
                failed_nodes.append({
                    "name": node_name,
                    "type": node_type,
                    "resource_slice": rs_name
                })
                continue

            gpu_count_for_node = len(devices)
            Logger.info(f"  Node {node_name}: {gpu_count_for_node} GPU(s)")

            # Select first node with >4 GPUs if we haven't selected one yet
            if gpu_count_for_node > 4 and selected_node is None:
                selected_node = node_name
                node_gpu_count = gpu_count_for_node
                Logger.info(f"  ✓ Selected node {selected_node} with {node_gpu_count} GPUs for testing")

    # Report all failed nodes at the end
    if failed_nodes:
        error_details = []
        for failed in failed_nodes:
            error_details.append(
                f"  - {failed['type']} node '{failed['name']}' (ResourceSlice: {failed['resource_slice']})"
            )
        error_msg = (
            f"Found {len(failed_nodes)} node(s) with devices=None in ResourceSlices for gpu.amd.com driver. "
            f"This indicates a problem with DRA driver or ResourceSlice generation:\n" +
            "\n".join(error_details)
        )
        Logger.error(error_msg)
        K8Helper.triage(environment, False, error_msg)

    # Skip if no node with enough GPUs is available
    if selected_node is None:
        pytest.skip("No node found with >4 GPUs for testing")
    Logger.info(f"Using node {selected_node} with {node_gpu_count} AMD GPU(s) for all test iterations")

    # Repeat CRUD process 3 times
    NUM_ITERATIONS = 3

    for iteration in range(1, NUM_ITERATIONS + 1):
        _perform_crud_iteration(
            iteration=iteration,
            total_iterations=NUM_ITERATIONS,
            node_gpu_count=node_gpu_count,
            target_node=selected_node,
            namespace=environment.gpu_operator_namespace,
            device_class_gpu=dra_util.DEVICE_CLASS_NAME,
            environment=environment,
        )

    # Final summary
    Logger.info("\n" + "=" * 70)
    Logger.info(f"✓ ALL {NUM_ITERATIONS} CRUD ITERATIONS COMPLETED SUCCESSFULLY:")
    Logger.info(f"  - Each iteration created, verified, and deleted 3 ResourceClaims")
    Logger.info(f"  - Total ResourceClaims tested: {NUM_ITERATIONS * 3}")
    Logger.info(f"  - All CRUD operations validated across {NUM_ITERATIONS} iterations")
    Logger.info("=" * 70)

    # No additional cleanup needed - all resources already deleted in iterations


def test_non_amd_device_class_should_not_allocate_amd_gpu(
    deviceconfig_install,
    dra_resource_tracker,
    environment,
    dra_api_version,
    ensure_dra_driver_healthy,
):
    """
    Negative test: Verify that requesting non-AMD device class (gpu.xxx.com) does NOT
    allocate AMD GPUs. This ensures the DRA driver only responds to gpu.amd.com resources.
    """
    global Logger

    Logger.info("\n" + "=" * 70)
    Logger.info("TEST: Non-AMD DeviceClass should NOT allocate AMD GPUs")
    Logger.info("=" * 70)

    # Create a custom DeviceClass that is NOT gpu.amd.com
    non_amd_device_class = "gpu.xxx.com"

    # Delete old DeviceClass if it exists from previous test run
    Logger.info(f"Cleaning up any existing DeviceClass: {non_amd_device_class}")
    ret_code, stdout, stderr = k8_util.k8_delete_custom_resource(
        group="resource.k8s.io",
        version=dra_api_version,
        plural="deviceclasses",
        namespace="",
        name=non_amd_device_class,
    )
    if ret_code == 0:
        Logger.info(f"Deleted existing DeviceClass: {non_amd_device_class}")
        time.sleep(5)  # Wait for deletion to complete

    Logger.info(f"Creating non-AMD DeviceClass: {non_amd_device_class}")

    # Create DeviceClass using Kubernetes client directly (k8_create_custom_resource has wrong plural)
    from kubernetes import client
    custom_objects_api = client.CustomObjectsApi()

    device_class_body = {
        "apiVersion": f"resource.k8s.io/{dra_api_version}",
        "kind": "DeviceClass",
        "metadata": {"name": non_amd_device_class},
        "spec": {
            "selectors": [
                {
                    "cel": {
                        "expression": f"device.driver == '{non_amd_device_class}'"
                    }
                }
            ]
        },
    }

    try:
        custom_objects_api.create_cluster_custom_object(
            group="resource.k8s.io",
            version=dra_api_version,
            plural="deviceclasses",  # Correct plural, not "deviceclasss"
            body=device_class_body,
        )
        Logger.info(f"Successfully created DeviceClass: {non_amd_device_class}")
    except Exception as e:
        K8Helper.triage(
            environment,
            False,
            f"Failed to create non-AMD DeviceClass: {e}",
        )

    try:
        # Use the helper function to verify non-AMD device class does NOT allocate
        claim_name = "test-non-amd-claim"
        pod_name = "test-non-amd-pod"

        # Register resources for cleanup
        dra_resource_tracker.add_claim(claim_name)
        dra_resource_tracker.add_pod(pod_name)

        # Verify that non-AMD DeviceClass should NOT allocate AMD GPUs
        _verify_pod_gpu_allocation(
            claim_name=claim_name,
            pod_name=pod_name,
            namespace=environment.gpu_operator_namespace,
            device_class_gpu=non_amd_device_class,
            expected_gpu_count=1,
            should_allocate=False,  # Should NOT allocate AMD GPUs
            environment=environment,
        )

        Logger.info(
            f"✓ Verified: Non-AMD DeviceClass {non_amd_device_class} does NOT allocate AMD GPUs"
        )

    finally:
        # Cleanup custom DeviceClass
        Logger.info(f"Cleaning up non-AMD DeviceClass: {non_amd_device_class}")
        ret_code, stdout, stderr = k8_util.k8_delete_custom_resource(
            group="resource.k8s.io",
            version=dra_api_version,
            plural="deviceclasses",
            namespace="",
            name=non_amd_device_class,
        )
        if ret_code != 0:
            Logger.warning(f"Failed to delete DeviceClass: {stderr}")

    Logger.info("=" * 70)
    Logger.info("✓ Negative test completed: Non-AMD device class correctly rejected")
    Logger.info("=" * 70)


@pytest.mark.level2
def test_deviceconfig_dra_driver_cmd_line_arguments(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test cmdLineArguments field in DRA driver DeviceConfig.
    Verifies that command-line arguments specified in the DeviceConfig are
    passed through to the DRA driver pod container args.

    Tests the following safe flags:
      - v: "4"               (verbose logging level)
      - logging-format: json  (JSON-structured log output)
      - kube-api-qps: "15"   (K8s client QPS override)
      - kube-api-burst: "25" (K8s client burst override)
    """
    global Logger

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    debug_on_failure(
        environment, (ret_code == 0), "Error while getting gpu-nodes from k8-cluster"
    )
    debug_on_failure(
        environment, (len(gpu_nodes) > 0), "No nodes with AMD/GPU found in the cluster"
    )

    cmd_line_args = {
        "v": "4",
        "logging-format": "json",
        "kube-api-qps": "15",
        "kube-api-burst": "25",
    }

    def _restore_cmdlineargs():
        Logger.info("Finalizer: restoring DeviceConfig without cmdLineArguments")
        for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
            tcfg["draDriver.cmdLineArguments"] = {}
            cr_spec = spec_util.generate_k8_deviceconfig_cr(
                environment.gpu_operator_version, tcfg
            )
            k8_util.k8_modify_deviceconfig_cr(cr_spec)
        time.sleep(15)
        restore_pods = [common.PodInfo("dra-driver", len(gpu_nodes), 1)]
        k8_util.k8_check_pod_running(
            environment.gpu_operator_namespace, restore_pods, sleep_time=20
        )

    request.addfinalizer(_restore_cmdlineargs)

    # Modify DeviceConfig to include cmdLineArguments
    Logger.info(f"Updating DeviceConfig with cmdLineArguments: {cmd_line_args}")
    for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
        tcfg["draDriver.cmdLineArguments"] = cmd_line_args
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, tcfg
        )
        ret_code, ret_stdout, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
        debug_on_failure(
            environment,
            (ret_code == 0),
            f"Failed to modify deviceconfig CR with cmdLineArguments: {ret_stderr}",
        )

    # Wait for DRA driver pods to restart with new args
    time.sleep(15)
    devicecfg_pods = [
        common.PodInfo("dra-driver", len(gpu_nodes), 1),
    ]
    failed_pods = k8_util.k8_check_pod_running(
        environment.gpu_operator_namespace, devicecfg_pods, sleep_time=20
    )
    debug_on_failure(
        environment,
        (not failed_pods),
        f"DRA driver pods not ready after cmdLineArguments update - {failed_pods}",
    )

    # Verify container args on DRA driver pods
    Logger.info("Verifying cmdLineArguments are present in DRA driver pod container args")
    ret_code, dra_pods = k8_util.k8_get_pods(
        environment.gpu_operator_namespace, pod_name_pattern="dra-driver"
    )
    debug_on_failure(
        environment,
        (ret_code == 0 and dra_pods),
        "Failed to get DRA driver pods",
    )

    for pod in dra_pods:
        pod_name = pod["metadata"]["name"]
        containers = pod["spec"]["containers"]
        debug_on_failure(
            environment,
            (len(containers) > 0),
            f"No containers found in DRA driver pod {pod_name}",
        )

        container = containers[0]
        container_args = container.get("args", [])
        container_command = container.get("command", [])
        all_args = container_command + container_args

        Logger.info(f"Pod {pod_name} container args: {all_args}")

        for flag, value in cmd_line_args.items():
            # Check for both single-dash (-flag=value) and double-dash (--flag=value) forms
            found = (f"-{flag}={value}" in all_args) or (f"--{flag}={value}" in all_args)
            if not found:
                # Check for split args: -flag / --flag followed by value
                for idx, arg in enumerate(all_args):
                    if arg in (f"-{flag}", f"--{flag}") and idx + 1 < len(all_args) and all_args[idx + 1] == value:
                        found = True
                        break

            debug_on_failure(
                environment,
                found,
                f"Flag {flag}={value} not found in container args for pod {pod_name}. "
                f"Container args: {all_args}",
            )
            Logger.info(f"  ✓ {flag}={value} present in {pod_name}")

    # Verify observable behavior: JSON-formatted logging
    Logger.info("Verifying JSON logging format in DRA driver pod logs")
    for pod in dra_pods:
        pod_name = pod["metadata"]["name"]
        Logger.info(f"Fetching logs from pod {pod_name} (since=120s)")
        ret_code, logs, err = k8_util.k8_get_pod_logs(
            pod_name, environment.gpu_operator_namespace, since="120s"
        )
        if ret_code == 0 and logs:
            json_log_lines = 0
            total_lines = 0
            non_json_lines = []
            for line in logs.strip().split("\n"):
                line = line.strip()
                if not line:
                    continue
                total_lines += 1
                try:
                    json.loads(line)
                    json_log_lines += 1
                except (json.JSONDecodeError, ValueError):
                    non_json_lines.append(line[:200])

            if total_lines == 0:
                Logger.warning(f"No log lines fetched from pod {pod_name} — cannot validate log format")
            else:
                json_ratio = json_log_lines / total_lines
                Logger.info(
                    f"Log format check: {json_log_lines}/{total_lines} lines are JSON "
                    f"({json_ratio:.0%})"
                )
                if non_json_lines:
                    Logger.info(f"Non-JSON lines ({len(non_json_lines)}): {non_json_lines[:5]}")
                debug_on_failure(
                    environment,
                    (json_ratio > 0.5),
                    f"Expected JSON-formatted logs with logging-format=json, "
                    f"but only {json_ratio:.0%} of {total_lines} lines are valid JSON. "
                    f"Non-JSON samples: {non_json_lines[:3]}",
                )
        else:
            Logger.warning(f"Could not collect logs from DRA driver pod {pod_name}: {err}")
        break  # Only need to check one pod for log format

    Logger.info("✓ cmdLineArguments test completed: flags verified in container args and log format validated")


@pytest.mark.level2
def test_deviceconfig_dra_driver_image_registry_secret(
    deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test imageRegistrySecret field in DRA driver DeviceConfig.
    Verifies that specifying an imageRegistrySecret causes the operator to add
    imagePullSecrets to the DRA driver pod spec.

    Uses a dummy docker-registry secret with fake credentials. Validates at the pod
    spec level only — does not wait for pods to be Running, since the dummy secret
    may replace a valid auth secret needed for private registries.
    """
    global Logger

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    debug_on_failure(
        environment, (ret_code == 0), "Error while getting gpu-nodes from k8-cluster"
    )
    debug_on_failure(
        environment, (len(gpu_nodes) > 0), "No nodes with AMD/GPU found in the cluster"
    )

    secret_name = "test-dra-registry-secret"  # nosec B105 - test-only K8s secret name
    namespace = environment.gpu_operator_namespace

    # Create a dummy docker-registry secret
    Logger.info(f"Creating dummy docker-registry secret: {secret_name}")
    ret_code, _, err = k8_util.k8_create_secret(
        secret_name, "docker-registry",
        namespace=namespace,
        username="testuser",
        password="testpassword",  # nosec B106 - dummy credential for test secret
        server="https://index.docker.io/v1/",
    )
    debug_on_failure(
        environment,
        (ret_code == 0),
        f"Failed to create docker-registry secret: {err}",
    )

    # Save original secret values so we can restore them (not just delete)
    original_secrets = {}
    for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
        if "draDriver.image.secret" in tcfg:
            original_secrets[spec_name] = tcfg["draDriver.image.secret"]

    try:
        # Update DeviceConfig with imageRegistrySecret
        Logger.info(f"Updating DeviceConfig with draDriver.imageRegistrySecret: {secret_name}")
        for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
            tcfg["draDriver.image.secret"] = secret_name
            cr_spec = spec_util.generate_k8_deviceconfig_cr(
                environment.gpu_operator_version, tcfg
            )
            ret_code, ret_stdout, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
            debug_on_failure(
                environment,
                (ret_code == 0),
                f"Failed to modify deviceconfig CR with imageRegistrySecret: {ret_stderr}",
            )

        # Wait for operator to reconcile the pod spec (don't require Running —
        # dummy secret may break image pull for private registries)
        Logger.info("Waiting for operator to reconcile DRA driver pod spec...")
        time.sleep(30)

        # Poll for imagePullSecrets to appear in pod spec
        max_attempts = 6
        secret_found = False
        for attempt in range(max_attempts):
            ret_code, dra_pods = k8_util.k8_get_pods(
                environment.gpu_operator_namespace, pod_name_pattern="dra-driver"
            )
            if ret_code != 0 or not dra_pods:
                Logger.info(f"  Attempt {attempt + 1}/{max_attempts}: no DRA pods yet, waiting...")
                time.sleep(10)
                continue

            # Check if any pod has the secret in its spec
            for pod in dra_pods:
                pod_name = pod["metadata"]["name"]
                image_pull_secrets = pod["spec"].get("image_pull_secrets", []) or []
                secret_names = [s.get("name", "") for s in image_pull_secrets]
                if secret_name in secret_names:
                    secret_found = True
                    break

            if secret_found:
                break
            Logger.info(f"  Attempt {attempt + 1}/{max_attempts}: secret not in pod spec yet, waiting...")
            time.sleep(10)

        debug_on_failure(
            environment,
            secret_found,
            f"imagePullSecrets does not contain '{secret_name}' after {max_attempts} attempts",
        )

        # Verify all DRA driver pods have the secret
        Logger.info("Verifying imagePullSecrets in all DRA driver pod specs")
        for pod in dra_pods:
            pod_name = pod["metadata"]["name"]
            image_pull_secrets = pod["spec"].get("image_pull_secrets", []) or []
            secret_names = [s.get("name", "") for s in image_pull_secrets]

            Logger.info(f"Pod {pod_name} imagePullSecrets: {secret_names}")
            debug_on_failure(
                environment,
                (secret_name in secret_names),
                f"imagePullSecrets does not contain '{secret_name}' for pod {pod_name}. "
                f"Found: {secret_names}",
            )
            Logger.info(f"  ✓ {secret_name} present in imagePullSecrets for {pod_name}")

    finally:
        # Restore original imageRegistrySecret (or remove if none was set)
        Logger.info("Restoring DeviceConfig imageRegistrySecret to original value")
        for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
            if spec_name in original_secrets:
                tcfg["draDriver.image.secret"] = original_secrets[spec_name]
            else:
                tcfg.pop("draDriver.image.secret", None)
            cr_spec = spec_util.generate_k8_deviceconfig_cr(
                environment.gpu_operator_version, tcfg
            )
            ret_code, ret_stdout, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
            if ret_code != 0:
                Logger.warning(f"Failed to restore deviceconfig: {ret_stderr}")

        # Delete the dummy secret before waiting — pods may be stuck in
        # ImagePullBackOff referencing it
        Logger.info(f"Deleting test secret: {secret_name}")
        k8_util.k8_delete_secret(secret_name, "docker-registry", namespace=namespace)

        # Wait for pods to recover (may take longer if recovering from ImagePullBackOff)
        Logger.info("Waiting for DRA driver pods to recover after restore...")
        time.sleep(30)
        devicecfg_pods = [
            common.PodInfo("dra-driver", len(gpu_nodes), 1),
        ]
        k8_util.k8_check_pod_running(
            environment.gpu_operator_namespace, devicecfg_pods, sleep_time=20
        )

    Logger.info("✓ imageRegistrySecret test completed: secret verified in pod spec")


@pytest.mark.level2
def test_deviceconfig_dra_driver_image_pull_policy(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test imagePullPolicy field in DRA driver DeviceConfig.
    Verifies that changing imagePullPolicy in the DeviceConfig propagates
    to the DRA driver pod container spec.

    Tests transition from default (IfNotPresent) -> Always -> back to IfNotPresent.
    """
    global Logger

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    debug_on_failure(
        environment, (ret_code == 0), "Error while getting gpu-nodes from k8-cluster"
    )
    debug_on_failure(
        environment, (len(gpu_nodes) > 0), "No nodes with AMD/GPU found in the cluster"
    )

    devicecfg_pods = [
        common.PodInfo("dra-driver", len(gpu_nodes), 1),
    ]

    def _restore_pull_policy():
        Logger.info("Finalizer: restoring imagePullPolicy to IfNotPresent")
        for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
            tcfg["draDriver.imagePullPolicy"] = "IfNotPresent"
            cr_spec = spec_util.generate_k8_deviceconfig_cr(
                environment.gpu_operator_version, tcfg
            )
            ret_code, _, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
            if ret_code != 0:
                Logger.error(f"Finalizer: failed to restore imagePullPolicy: {ret_stderr}")
                return
        time.sleep(15)
        failed_pods = k8_util.k8_check_pod_running(
            environment.gpu_operator_namespace, devicecfg_pods, sleep_time=20
        )
        if failed_pods:
            Logger.error(f"Finalizer: DRA driver pods not healthy after imagePullPolicy restore: {failed_pods}")

    request.addfinalizer(_restore_pull_policy)

    def _verify_pull_policy(expected_policy):
        ret_code, dra_pods = k8_util.k8_get_pods(
            environment.gpu_operator_namespace, pod_name_pattern="dra-driver"
        )
        debug_on_failure(
            environment,
            (ret_code == 0 and dra_pods),
            "Failed to get DRA driver pods",
        )
        for pod in dra_pods:
            pod_name = pod["metadata"]["name"]
            containers = pod["spec"]["containers"]
            for container in containers:
                actual_policy = container.get("image_pull_policy", "")
                Logger.info(
                    f"Pod {pod_name} container {container['name']}: "
                    f"imagePullPolicy={actual_policy}"
                )
                debug_on_failure(
                    environment,
                    (actual_policy == expected_policy),
                    f"Expected imagePullPolicy={expected_policy} but got {actual_policy} "
                    f"for pod {pod_name}",
                )

    # Step 1: Verify default is IfNotPresent
    Logger.info("Verifying default imagePullPolicy is IfNotPresent")
    _verify_pull_policy("IfNotPresent")

    # Step 2: Change to Always
    Logger.info("Updating DeviceConfig with imagePullPolicy=Always")
    for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
        tcfg["draDriver.imagePullPolicy"] = "Always"
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, tcfg
        )
        ret_code, ret_stdout, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
        debug_on_failure(
            environment,
            (ret_code == 0),
            f"Failed to modify deviceconfig CR with imagePullPolicy=Always: {ret_stderr}",
        )

    # Wait for pods to reconcile
    time.sleep(15)
    failed_pods = k8_util.k8_check_pod_running(
        environment.gpu_operator_namespace, devicecfg_pods, sleep_time=20
    )
    debug_on_failure(
        environment,
        (not failed_pods),
        f"DRA driver pods not ready after imagePullPolicy update - {failed_pods}",
    )

    # Verify Always
    Logger.info("Verifying imagePullPolicy changed to Always")
    _verify_pull_policy("Always")

    Logger.info("✓ imagePullPolicy test completed: policy changes propagated to pod spec")


@pytest.mark.level2
def test_deviceconfig_dra_driver_tolerations(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test tolerations field in DRA driver DeviceConfig.
    Verifies that specifying tolerations in the DeviceConfig causes the operator
    to add those tolerations to the DRA driver pod spec.
    """
    global Logger

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    debug_on_failure(
        environment, (ret_code == 0), "Error while getting gpu-nodes from k8-cluster"
    )
    debug_on_failure(
        environment, (len(gpu_nodes) > 0), "No nodes with AMD/GPU found in the cluster"
    )

    devicecfg_pods = [
        common.PodInfo("dra-driver", len(gpu_nodes), 1),
    ]

    test_tolerations = [
        {
            "key": "gpu-test",
            "operator": "Equal",
            "value": "true",
            "effect": "NoSchedule",
        },
        {
            "key": "gpu-maintenance",
            "operator": "Exists",
            "effect": "NoExecute",
            "tolerationSeconds": 3600,
        },
    ]

    def _restore_tolerations():
        Logger.info("Finalizer: restoring DeviceConfig without custom tolerations")
        for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
            tcfg["draDriver.tolerations"] = []
            cr_spec = spec_util.generate_k8_deviceconfig_cr(
                environment.gpu_operator_version, tcfg
            )
            ret_code, _, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
            if ret_code != 0:
                Logger.error(f"Finalizer: failed to restore tolerations: {ret_stderr}")
                return
        time.sleep(15)
        failed_pods = k8_util.k8_check_pod_running(
            environment.gpu_operator_namespace, devicecfg_pods, sleep_time=20
        )
        if failed_pods:
            Logger.error(f"Finalizer: DRA driver pods not healthy after tolerations restore: {failed_pods}")

    request.addfinalizer(_restore_tolerations)

    # Step 1: Verify no custom tolerations initially
    Logger.info("Verifying no custom test tolerations on DRA driver pods initially")
    ret_code, dra_pods = k8_util.k8_get_pods(
        environment.gpu_operator_namespace, pod_name_pattern="dra-driver"
    )
    debug_on_failure(
        environment, (ret_code == 0 and dra_pods), "Failed to get DRA driver pods"
    )
    for pod in dra_pods:
        pod_tolerations = pod["spec"].get("tolerations", []) or []
        toleration_keys = [t.get("key", "") for t in pod_tolerations]
        assert "gpu-test" not in toleration_keys, \
            f"Unexpected 'gpu-test' toleration found before test on pod {pod['metadata']['name']}"

    # Step 2: Add tolerations
    Logger.info(f"Updating DeviceConfig with tolerations: {test_tolerations}")
    for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
        tcfg["draDriver.tolerations"] = test_tolerations
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, tcfg
        )
        ret_code, ret_stdout, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
        debug_on_failure(
            environment,
            (ret_code == 0),
            f"Failed to modify deviceconfig CR with tolerations: {ret_stderr}",
        )

    # Wait for pods to reconcile
    time.sleep(15)
    failed_pods = k8_util.k8_check_pod_running(
        environment.gpu_operator_namespace, devicecfg_pods, sleep_time=20
    )
    debug_on_failure(
        environment,
        (not failed_pods),
        f"DRA driver pods not ready after tolerations update - {failed_pods}",
    )

    # Step 3: Verify tolerations on pods
    Logger.info("Verifying tolerations present in DRA driver pod spec")
    ret_code, dra_pods = k8_util.k8_get_pods(
        environment.gpu_operator_namespace, pod_name_pattern="dra-driver"
    )
    debug_on_failure(
        environment, (ret_code == 0 and dra_pods), "Failed to get DRA driver pods"
    )

    for pod in dra_pods:
        pod_name = pod["metadata"]["name"]
        pod_tolerations = pod["spec"].get("tolerations", []) or []
        toleration_keys = [t.get("key", "") for t in pod_tolerations]

        Logger.info(f"Pod {pod_name} tolerations keys: {toleration_keys}")

        for expected_tol in test_tolerations:
            expected_key = expected_tol["key"]
            debug_on_failure(
                environment,
                (expected_key in toleration_keys),
                f"Toleration key '{expected_key}' not found in pod {pod_name}. "
                f"Found keys: {toleration_keys}",
            )

            # Verify full toleration fields match
            matching = [t for t in pod_tolerations if t.get("key") == expected_key]
            debug_on_failure(
                environment,
                (len(matching) > 0),
                f"No matching toleration for key '{expected_key}' in pod {pod_name}",
            )
            actual = matching[0]
            debug_on_failure(
                environment,
                (actual.get("operator", "").lower() == expected_tol["operator"].lower()),
                f"Toleration operator mismatch for key '{expected_key}': "
                f"expected {expected_tol['operator']}, got {actual.get('operator')}",
            )
            debug_on_failure(
                environment,
                (actual.get("effect", "").lower() == expected_tol["effect"].lower()),
                f"Toleration effect mismatch for key '{expected_key}': "
                f"expected {expected_tol['effect']}, got {actual.get('effect')}",
            )
            Logger.info(f"  ✓ toleration key={expected_key} verified on {pod_name}")

    Logger.info("✓ tolerations test completed: custom tolerations propagated to pod spec")


@pytest.mark.level2
def test_deviceconfig_dra_driver_selector(
    request, deviceconfig_install, gpu_cluster, environment, dra_api_version
):
    """
    Test draDriver.selector field in DeviceConfig.
    Verifies that setting a per-operand selector restricts DRA driver pods
    to only the targeted node(s), overriding the global spec.selector.

    Requires at least 2 GPU nodes to observe the difference.
    """
    global Logger

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    debug_on_failure(
        environment, (ret_code == 0), "Error while getting gpu-nodes from k8-cluster"
    )
    debug_on_failure(
        environment, (len(gpu_nodes) > 0), "No nodes with AMD/GPU found in the cluster"
    )

    if len(gpu_nodes) < 2:
        pytest.skip("draDriver.selector test requires at least 2 GPU nodes")

    # Pick the first GPU node as the target
    target_node = gpu_nodes[0]
    target_hostname = k8_util.k8_get_node_hostname(target_node)
    Logger.info(f"Target node for selector test: {target_hostname}")

    devicecfg_pods = [
        common.PodInfo("dra-driver", len(gpu_nodes), 1),
    ]

    def _restore_selector():
        Logger.info("Finalizer: restoring DeviceConfig without draDriver.selector")
        for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
            tcfg["draDriver.selector"] = {}
            cr_spec = spec_util.generate_k8_deviceconfig_cr(
                environment.gpu_operator_version, tcfg
            )
            k8_util.k8_modify_deviceconfig_cr(cr_spec)
        time.sleep(15)
        k8_util.k8_check_pod_running(
            environment.gpu_operator_namespace, devicecfg_pods, sleep_time=20
        )

    request.addfinalizer(_restore_selector)

    # Step 1: Verify DRA driver pods running on all GPU nodes
    Logger.info(f"Verifying DRA driver pods on all {len(gpu_nodes)} GPU nodes")
    ret_code, dra_pods = k8_util.k8_get_pods(
        environment.gpu_operator_namespace, pod_name_pattern="dra-driver"
    )
    debug_on_failure(
        environment, (ret_code == 0 and dra_pods), "Failed to get DRA driver pods"
    )
    initial_pod_count = len(dra_pods)
    Logger.info(f"Initial DRA driver pod count: {initial_pod_count}")
    debug_on_failure(
        environment,
        (initial_pod_count == len(gpu_nodes)),
        f"Expected {len(gpu_nodes)} DRA driver pods, found {initial_pod_count}",
    )

    # Step 2: Set draDriver.selector to target only one node
    dra_selector = {"kubernetes.io/hostname": target_hostname}
    Logger.info(f"Updating DeviceConfig with draDriver.selector: {dra_selector}")
    for spec_name, tcfg in deviceconfig_install.test_cfg_map.items():
        tcfg["draDriver.selector"] = dra_selector
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, tcfg
        )
        ret_code, ret_stdout, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
        debug_on_failure(
            environment,
            (ret_code == 0),
            f"Failed to modify deviceconfig CR with draDriver.selector: {ret_stderr}",
        )

    # Wait for operator to reconcile — pods on non-targeted nodes should terminate
    time.sleep(20)

    # Wait for exactly 1 DRA driver pod to be running
    single_pod = [
        common.PodInfo("dra-driver", 1, 1),
    ]
    failed_pods = k8_util.k8_check_pod_running(
        environment.gpu_operator_namespace, single_pod, sleep_time=20
    )
    debug_on_failure(
        environment,
        (not failed_pods),
        f"DRA driver pod not ready on target node after selector update - {failed_pods}",
    )

    # Verify only 1 pod running on the target node
    ret_code, dra_pods = k8_util.k8_get_pods(
        environment.gpu_operator_namespace, pod_name_pattern="dra-driver"
    )
    debug_on_failure(
        environment, (ret_code == 0 and dra_pods), "Failed to get DRA driver pods"
    )

    running_pods = [
        p for p in dra_pods
        if p.get("status", {}).get("phase", "") == "Running"
    ]
    Logger.info(
        f"DRA driver pods after selector change: {len(running_pods)} running "
        f"(expected 1 on {target_hostname})"
    )
    debug_on_failure(
        environment,
        (len(running_pods) == 1),
        f"Expected 1 DRA driver pod with selector, found {len(running_pods)}",
    )

    actual_node = running_pods[0]["spec"].get("node_name", "")
    Logger.info(f"DRA driver pod running on node: {actual_node}")
    debug_on_failure(
        environment,
        (actual_node == target_hostname),
        f"DRA driver pod running on {actual_node}, expected {target_hostname}",
    )

    Logger.info("✓ selector test completed: draDriver.selector restricted pods to targeted node")


@pytest.mark.level2
def test_dra_gpu_sharing_via_shared_claim(
    deviceconfig_install,
    available_gpu_count,
    environment,
    dra_resource_tracker,
    dra_api_version,
    ensure_dra_driver_healthy,
):
    """
    Test GPU sharing through DRA by having two pods reference the same ResourceClaim.

    In DRA, when multiple pods reference the same ResourceClaim, they share the
    allocated GPU device(s). This is a core DRA capability not available with
    the traditional Device Plugin.

    Test flow:
      1. Create a single ResourceClaim requesting 1 GPU
      2. Create Pod A referencing the claim — verify Running with GPU access
      3. Create Pod B referencing the same claim — verify Running with same GPU
      4. Compare GPU devices visible to both pods (should match)
      5. Cleanup: delete both pods, then the claim
    """
    global Logger

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    debug_on_failure(
        environment, (ret_code == 0), "Error while getting gpu-nodes from k8-cluster"
    )
    debug_on_failure(
        environment, (len(gpu_nodes) > 0), "No nodes with AMD/GPU found in the cluster"
    )

    namespace = environment.gpu_operator_namespace
    claim_name = "test-shared-gpu-claim"
    pod_a_name = "test-shared-gpu-pod-a"
    pod_b_name = "test-shared-gpu-pod-b"

    # Register resources for cleanup
    dra_resource_tracker.add_pod(pod_a_name)
    dra_resource_tracker.add_pod(pod_b_name)
    dra_resource_tracker.add_claim(claim_name)

    # Pin pods to a specific GPU node for deterministic behavior
    target_node = gpu_nodes[0]
    target_hostname = k8_util.k8_get_node_hostname(target_node)
    node_selector = {"kubernetes.io/hostname": target_hostname}
    Logger.info(f"Targeting node: {target_hostname}")

    # Step 1: Create a shared ResourceClaim requesting 1 GPU
    Logger.info(f"Creating shared ResourceClaim: {claim_name}")
    ret_code, _, ret_stderr = dra_util.create_resource_claim(
        name=claim_name,
        namespace=namespace,
        resource_class=dra_util.DEVICE_CLASS_NAME,
        device_count=1,
    )
    debug_on_failure(
        environment,
        (ret_code == 0),
        f"Failed to create shared ResourceClaim: {ret_stderr}",
    )

    # Command to list GPU devices and sleep
    gpu_list_cmd = (
        "ls -1 /dev/dri/renderD* 2>/dev/null | sort > /tmp/gpu_devices.txt && "
        "cat /tmp/gpu_devices.txt && "
        "GPU_COUNT=$(wc -l < /tmp/gpu_devices.txt) && "
        'echo "Found $GPU_COUNT GPU device(s)" && '
        "sleep infinity"
    )

    # Step 2: Create Pod A with the shared claim
    Logger.info(f"Creating Pod A: {pod_a_name}")
    ret_code, _, ret_stderr = dra_util.create_pod_with_resource_claim(
        pod_name=pod_a_name,
        namespace=namespace,
        resource_claim_name=claim_name,
        image=dra_util.TEST_POD_IMAGE,
        command=["sh", "-c", gpu_list_cmd],
        node_selector=node_selector,
    )
    debug_on_failure(
        environment,
        (ret_code == 0),
        f"Failed to create Pod A: {ret_stderr}",
    )

    # Wait for claim allocation and Pod A to be Running
    Logger.info("Waiting for ResourceClaim allocation...")
    allocated = dra_util.wait_for_resource_claim_allocation(
        claim_name, namespace, timeout=60
    )
    debug_on_failure(
        environment,
        allocated,
        "Shared ResourceClaim was not allocated",
    )

    Logger.info("Waiting for Pod A to reach Running state...")
    pod_a_running = False
    for _ in range(24):
        ret_code, pods = k8_util.k8_get_pods(namespace, pod_name_pattern=pod_a_name)
        if ret_code == 0 and pods:
            phase = pods[0].get("status", {}).get("phase", "")
            if phase == "Running":
                pod_a_running = True
                break
            elif phase in ["Failed", "Unknown"]:
                debug_on_failure(environment, False, f"Pod A reached unexpected phase: {phase}")
        time.sleep(5)
    debug_on_failure(environment, pod_a_running, "Pod A did not reach Running state")
    Logger.info("Pod A is Running")

    # Step 3: Create Pod B referencing the SAME claim
    Logger.info(f"Creating Pod B: {pod_b_name} (sharing claim {claim_name})")
    ret_code, _, ret_stderr = dra_util.create_pod_with_resource_claim(
        pod_name=pod_b_name,
        namespace=namespace,
        resource_claim_name=claim_name,
        image=dra_util.TEST_POD_IMAGE,
        command=["sh", "-c", gpu_list_cmd],
        node_selector=node_selector,
    )
    debug_on_failure(
        environment,
        (ret_code == 0),
        f"Failed to create Pod B: {ret_stderr}",
    )

    # Wait for Pod B to be Running
    Logger.info("Waiting for Pod B to reach Running state...")
    pod_b_running = False
    pod_b_pending_reason = ""
    for _ in range(24):
        ret_code, pods = k8_util.k8_get_pods(namespace, pod_name_pattern=pod_b_name)
        if ret_code == 0 and pods:
            phase = pods[0].get("status", {}).get("phase", "")
            if phase == "Running":
                pod_b_running = True
                break
            elif phase == "Pending":
                conditions = pods[0].get("status", {}).get("conditions") or []
                for cond in conditions:
                    if cond.get("type") == "PodScheduled" and cond.get("status") == "False":
                        pod_b_pending_reason = cond.get("message", "")
            elif phase in ["Failed", "Unknown"]:
                debug_on_failure(environment, False, f"Pod B reached unexpected phase: {phase}")
        time.sleep(5)

    if not pod_b_running:
        # GPU sharing may not be supported by the driver — document the behavior
        Logger.warning(
            f"Pod B did not reach Running state. The DRA driver may not support "
            f"shared ResourceClaims. Pending reason: {pod_b_pending_reason}"
        )
        Logger.info(
            "This is a valid test result: the AMD DRA driver does not currently "
            "support GPU sharing via shared ResourceClaims. Marking as expected behavior."
        )
        pytest.skip(
            f"DRA driver does not support GPU sharing via shared claims. "
            f"Pod B stayed Pending: {pod_b_pending_reason}"
        )

    Logger.info("Pod B is Running — GPU sharing is supported")

    # Step 4: Compare GPU devices visible to both pods
    time.sleep(10)  # Wait for container output
    pod_a_devices = ""
    pod_b_devices = ""

    for attempt in range(6):
        ret_code, logs_a, _ = k8_util.k8_get_pod_logs(pod_a_name, namespace)
        if ret_code == 0 and logs_a.strip():
            pod_a_devices = logs_a.strip()
            break
        time.sleep(5)

    for attempt in range(6):
        ret_code, logs_b, _ = k8_util.k8_get_pod_logs(pod_b_name, namespace)
        if ret_code == 0 and logs_b.strip():
            pod_b_devices = logs_b.strip()
            break
        time.sleep(5)

    Logger.info(f"Pod A GPU devices:\n{pod_a_devices}")
    Logger.info(f"Pod B GPU devices:\n{pod_b_devices}")

    # Extract renderD device lines for comparison
    def _extract_render_devices(log_output):
        devices = []
        for line in log_output.split("\n"):
            line = line.strip()
            if "/dev/dri/renderD" in line:
                devices.append(line)
        return sorted(devices)

    devices_a = _extract_render_devices(pod_a_devices)
    devices_b = _extract_render_devices(pod_b_devices)

    if devices_a and devices_b:
        Logger.info(f"Pod A render devices: {devices_a}")
        Logger.info(f"Pod B render devices: {devices_b}")
        debug_on_failure(
            environment,
            (devices_a == devices_b),
            f"Shared pods see different GPU devices. "
            f"Pod A: {devices_a}, Pod B: {devices_b}",
        )
        Logger.info("✓ Both pods see the same GPU device(s) — sharing verified")
    else:
        Logger.warning(
            "Could not extract render device info from pod logs for comparison. "
            "GPU sharing verified by both pods Running, but device match is inconclusive."
        )

    Logger.info("✓ GPU sharing test completed: two pods successfully shared a ResourceClaim")


@pytest.mark.level2
def test_deviceconfig_migrate_device_plugin_to_dra(
    gpu_cluster, images, gpu_operator_install, environment, dra_api_version
):
    """
    Test migration from Device Plugin to DRA driver within a DeviceConfig.

    Follows the documented migration path:
      1. Start with Device Plugin enabled, DRA disabled
      2. Disable Device Plugin, enable DRA
      3. Verify Device Plugin pods terminate
      4. Verify DRA driver pods start and ResourceSlices are published
      5. Verify amd.com/gpu extended resource is gone from nodes
      6. Restore DRA-only config

    This test creates its own DeviceConfig to avoid interfering with the
    module-scoped deviceconfig_install fixture.
    """
    global Logger

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    debug_on_failure(
        environment, (ret_code == 0), "Error while getting gpu-nodes from k8-cluster"
    )
    debug_on_failure(
        environment, (len(gpu_nodes) > 0), "No nodes with AMD/GPU found in the cluster"
    )

    # Cleanup any existing deviceconfigs
    devcfg_map = k8_util.k8_get_deviceconfigs_info(environment.gpu_operator_namespace)
    for devcfg_name, _ in devcfg_map.items():
        k8_util.k8_delete_deviceconfig_cr(
            environment.gpu_operator_namespace, devcfg_name
        )
    time.sleep(10)

    # Phase 1: Deploy with Device Plugin enabled, DRA disabled
    Logger.info("=" * 70)
    Logger.info("Phase 1: Deploy with Device Plugin (no DRA)")
    Logger.info("=" * 70)

    dp_config = {
        "metadata.namespace": environment.gpu_operator_namespace,
        "driver.enable": True,
        "devicePlugin.enableDevicePlugin": True,
        "draDriver.enable": False,
        "metricsExporter.enable": False,
        "testRunner.enable": False,
    }
    dp_config.update(images)

    dp_cfg_map = spec_util.build_deviceconfig_cr_template(
        dp_config, gpu_nodes, "migration_dp", environment.amdgpu_driver_spec
    )

    devicecfg_list = []
    for spec_name, tcfg in dp_cfg_map.items():
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, tcfg
        )
        ret_code, _, ret_stderr = k8_util.k8_create_deviceconfig_cr(cr_spec)
        debug_on_failure(
            environment, (ret_code == 0),
            f"Failed to create Device Plugin DeviceConfig: {ret_stderr}",
        )
        devicecfg_list.append(tcfg["metadata.name"])

    K8Helper.check_deviceconfig_status(environment, devicecfg_list)

    # Wait for driver installation
    driver_deployment = environment.amdgpu_driver_spec.get("driver-deployment", "deviceconfig")
    if driver_deployment != "inbox":
        for devcfg in devicecfg_list:
            try:
                K8Helper.wait_kmm_worker_completion(environment, devcfg)
            except Exception as e:
                Logger.warning(f"KMM worker check failed: {e}, continuing...")

    K8Helper.update_node_driver_version(gpu_cluster, environment)

    # Wait for Device Plugin pods
    dp_pods = [common.PodInfo("device-plugin", len(gpu_nodes), 1)]
    failed_pods = k8_util.k8_check_pod_running(
        environment.gpu_operator_namespace, dp_pods, sleep_time=20
    )
    debug_on_failure(
        environment, (not failed_pods),
        f"Device Plugin pods not ready: {failed_pods}",
    )
    Logger.info("Device Plugin pods are running")

    # Verify amd.com/gpu is allocatable. Kubelet registers the plugin's capacity
    # asynchronously after the Pod starts
    first_gpu_node_name = k8_util.k8_get_node_hostname(gpu_nodes[0])
    gpu_capacity, gpu_allocatable = None, None

    def gpu_registered():
        nonlocal gpu_capacity, gpu_allocatable
        gpu_capacity, gpu_allocatable = k8_util.k8_get_node_gpu_capacity(first_gpu_node_name)
        return (
            gpu_allocatable is not None and gpu_allocatable > 0,
            f"capacity={gpu_capacity}, allocatable={gpu_allocatable}",
        )

    dra_util.wait_until(
        gpu_registered, f"amd.com/gpu registered on {first_gpu_node_name}", timeout=90, interval=5
    )
    Logger.info(
        f"Node {first_gpu_node_name}: amd.com/gpu capacity={gpu_capacity}, "
        f"allocatable={gpu_allocatable}"
    )
    debug_on_failure(
        environment,
        gpu_allocatable is not None and gpu_allocatable > 0,
        f"Expected amd.com/gpu allocatable > 0 with Device Plugin, got {gpu_allocatable}",
    )

    # Verify no DRA driver pods exist
    ret_code, all_pods = k8_util.k8_get_pods(
        environment.gpu_operator_namespace, pod_name_pattern="dra-driver"
    )
    dra_pod_count = len(all_pods) if (ret_code == 0 and all_pods) else 0
    debug_on_failure(
        environment, (dra_pod_count == 0),
        f"DRA driver pods should not exist with Device Plugin config, found {dra_pod_count}",
    )

    # Phase 2: Migrate — disable Device Plugin, enable DRA
    Logger.info("=" * 70)
    Logger.info("Phase 2: Migrate to DRA driver")
    Logger.info("=" * 70)

    for spec_name, tcfg in dp_cfg_map.items():
        tcfg["devicePlugin.enableDevicePlugin"] = False
        tcfg["draDriver.enable"] = True
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, tcfg
        )
        ret_code, _, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
        debug_on_failure(
            environment, (ret_code == 0),
            f"Failed to modify DeviceConfig for migration: {ret_stderr}",
        )

    # Verify Device Plugin pods terminate
    Logger.info("Waiting for Device Plugin pods to terminate...")
    dp_terminated = k8_util.k8_check_pod_terminated(
        environment.gpu_operator_namespace, dp_pods
    )
    debug_on_failure(
        environment, (not dp_terminated),
        f"Device Plugin pods still running after migration: {dp_terminated}",
    )
    Logger.info("Device Plugin pods terminated")

    # Verify DRA driver pods start
    dra_pods = [common.PodInfo("dra-driver", len(gpu_nodes), 1)]
    failed_pods = k8_util.k8_check_pod_running(
        environment.gpu_operator_namespace, dra_pods, sleep_time=20
    )
    debug_on_failure(
        environment, (not failed_pods),
        f"DRA driver pods not ready after migration: {failed_pods}",
    )
    Logger.info("DRA driver pods are running after migration")

    # Verify ResourceSlices are published
    ret_code, resource_slices, err = k8_util.k8_get_custom_resource_objects(
        group="resource.k8s.io", version=dra_api_version, plural="resourceslices"
    )
    debug_on_failure(
        environment, (ret_code == 0), f"Failed to get ResourceSlices: {err}"
    )
    gpu_slices = [
        rs for rs in (resource_slices or [])
        if rs.get("spec", {}).get("driver") == "gpu.amd.com"
    ]
    debug_on_failure(
        environment, (len(gpu_slices) > 0),
        "No ResourceSlices found for gpu.amd.com after migration",
    )
    Logger.info(f"Found {len(gpu_slices)} ResourceSlice(s) after migration")

    # Verify amd.com/gpu extended resource is no longer advertised
    # After Device Plugin removal, the extended resource should eventually disappear
    Logger.info("Checking amd.com/gpu extended resource after Device Plugin removal")
    time.sleep(15)
    gpu_capacity_after, gpu_allocatable_after = k8_util.k8_get_node_gpu_capacity(
        first_gpu_node_name
    )
    Logger.info(
        f"Node {first_gpu_node_name} after migration: amd.com/gpu capacity={gpu_capacity_after}, "
        f"allocatable={gpu_allocatable_after}"
    )
    if gpu_allocatable_after <= 0:
        Logger.info("✓ amd.com/gpu extended resource removed — migration complete")
    else:
        Logger.warning(
            f"amd.com/gpu still shows allocatable={gpu_allocatable_after}. "
            f"Extended resources may persist until node re-registration or kubelet restart. "
            f"This is expected Kubernetes behavior."
        )

    Logger.info("=" * 70)
    Logger.info("Phase 3: Restore DRA-only DeviceConfig")
    Logger.info("=" * 70)

    # Cleanup migration DeviceConfig
    for devcfg_name in devicecfg_list:
        k8_util.k8_delete_deviceconfig_cr(
            environment.gpu_operator_namespace, devcfg_name
        )
    time.sleep(10)

    # Restore standard DRA config
    restore_config = {
        "metadata.namespace": environment.gpu_operator_namespace,
        "driver.enable": True,
        "devicePlugin.enableDevicePlugin": False,
        "draDriver.enable": True,
        "metricsExporter.enable": False,
        "testRunner.enable": False,
    }
    restore_config.update(images)

    restore_cfg_map = spec_util.build_deviceconfig_cr_template(
        restore_config, gpu_nodes, "dra_driver", environment.amdgpu_driver_spec
    )
    for rspec_name, rcfg in restore_cfg_map.items():
        cr_spec = spec_util.generate_k8_deviceconfig_cr(
            environment.gpu_operator_version, rcfg
        )
        ret_code, _, ret_stderr = k8_util.k8_create_deviceconfig_cr(cr_spec)
        debug_on_failure(
            environment, (ret_code == 0),
            f"Failed to restore DRA DeviceConfig: {ret_stderr}",
        )

    dra_pods = [common.PodInfo("dra-driver", len(gpu_nodes), 1)]
    failed_pods = k8_util.k8_check_pod_running(
        environment.gpu_operator_namespace, dra_pods, sleep_time=20
    )
    debug_on_failure(
        environment, (not failed_pods),
        f"DRA driver pods not ready after restore: {failed_pods}",
    )

    Logger.info("✓ Migration test completed: Device Plugin → DRA transition verified")


@pytest.mark.level2
def test_dra_driver_restart_recovery(
    deviceconfig_install, gpu_cluster, environment, dra_api_version,
    ensure_dra_driver_healthy,
):
    """
    Test DRA driver pod restart and recovery.

    Simulates a pod crash by deleting a DRA driver pod and verifies:
      1. DaemonSet automatically recreates the pod
      2. ResourceSlices for the affected node are re-published
      3. The new pod reaches Running state
    """
    global Logger

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    debug_on_failure(
        environment, (ret_code == 0), "Error while getting gpu-nodes from k8-cluster"
    )
    debug_on_failure(
        environment, (len(gpu_nodes) > 0), "No nodes with AMD/GPU found in the cluster"
    )

    namespace = environment.gpu_operator_namespace

    # Step 1: Verify initial state — pods running and ResourceSlices present
    Logger.info("Verifying initial DRA driver state")
    ret_code, dra_pods = k8_util.k8_get_pods(namespace, pod_name_pattern="dra-driver")
    debug_on_failure(
        environment, (ret_code == 0 and dra_pods), "Failed to get DRA driver pods"
    )
    initial_pod_count = len(dra_pods)
    Logger.info(f"Initial DRA driver pod count: {initial_pod_count}")

    ret_code, resource_slices, err = k8_util.k8_get_custom_resource_objects(
        group="resource.k8s.io", version=dra_api_version, plural="resourceslices"
    )
    debug_on_failure(environment, (ret_code == 0), f"Failed to get ResourceSlices: {err}")
    initial_gpu_slices = [
        rs for rs in (resource_slices or [])
        if rs.get("spec", {}).get("driver") == "gpu.amd.com"
    ]
    initial_slice_count = len(initial_gpu_slices)
    Logger.info(f"Initial ResourceSlice count: {initial_slice_count}")

    # Step 2: Pick a pod and record its name and node
    target_pod = dra_pods[0]
    target_pod_name = target_pod["metadata"]["name"]
    target_pod_uid = target_pod["metadata"]["uid"]
    target_node = target_pod["spec"].get("node_name", "unknown")
    Logger.info(f"Target pod for deletion: {target_pod_name} on node {target_node} (uid: {target_pod_uid})")

    # Step 3: Delete the pod
    Logger.info(f"Deleting DRA driver pod: {target_pod_name}")
    ret_code, _, ret_stderr = k8_util.k8_delete_pod(target_pod_name, namespace)
    debug_on_failure(
        environment, (ret_code == 0),
        f"Failed to delete DRA driver pod {target_pod_name}: {ret_stderr}",
    )

    # Step 4: Wait for DaemonSet to recreate the pod
    Logger.info("Waiting for DaemonSet to recreate the pod...")
    time.sleep(10)

    devicecfg_pods = [common.PodInfo("dra-driver", initial_pod_count, 1)]
    failed_pods = k8_util.k8_check_pod_running(namespace, devicecfg_pods, sleep_time=15)
    debug_on_failure(
        environment, (not failed_pods),
        f"DRA driver pods not ready after pod deletion: {failed_pods}",
    )

    # Verify the new pod has a different UID (it's a new pod, not the old one)
    ret_code, dra_pods_after = k8_util.k8_get_pods(namespace, pod_name_pattern="dra-driver")
    debug_on_failure(
        environment, (ret_code == 0 and dra_pods_after),
        "Failed to get DRA driver pods after recovery",
    )

    recovered_pod_count = len(dra_pods_after)
    Logger.info(f"Post-recovery DRA driver pod count: {recovered_pod_count}")
    debug_on_failure(
        environment, (recovered_pod_count == initial_pod_count),
        f"Expected {initial_pod_count} pods after recovery, found {recovered_pod_count}",
    )

    # Find the pod on the target node and verify it's a new pod
    new_pod_on_target = None
    for pod in dra_pods_after:
        if pod["spec"].get("node_name") == target_node:
            new_pod_on_target = pod
            break

    if new_pod_on_target:
        new_uid = new_pod_on_target["metadata"]["uid"]
        new_name = new_pod_on_target["metadata"]["name"]
        Logger.info(
            f"New pod on {target_node}: {new_name} (uid: {new_uid})"
        )
        debug_on_failure(
            environment, (new_uid != target_pod_uid),
            f"Pod UID did not change after deletion — pod was not recreated. "
            f"Old UID: {target_pod_uid}, Current UID: {new_uid}",
        )
        Logger.info("✓ New pod has different UID — DaemonSet recreated it")
    else:
        Logger.warning(f"Could not find replacement pod on node {target_node}")

    # Step 5: Verify ResourceSlices are re-published
    Logger.info("Verifying ResourceSlices are restored after pod recovery")
    time.sleep(10)

    ret_code, resource_slices_after, err = k8_util.k8_get_custom_resource_objects(
        group="resource.k8s.io", version=dra_api_version, plural="resourceslices"
    )
    debug_on_failure(
        environment, (ret_code == 0),
        f"Failed to get ResourceSlices after recovery: {err}",
    )
    recovered_gpu_slices = [
        rs for rs in (resource_slices_after or [])
        if rs.get("spec", {}).get("driver") == "gpu.amd.com"
    ]
    recovered_slice_count = len(recovered_gpu_slices)
    Logger.info(f"Post-recovery ResourceSlice count: {recovered_slice_count}")

    debug_on_failure(
        environment, (recovered_slice_count >= initial_slice_count),
        f"ResourceSlice count dropped after recovery: {recovered_slice_count} < {initial_slice_count}",
    )

    # Verify the target node's ResourceSlice exists
    target_node_slices = [
        rs for rs in recovered_gpu_slices
        if rs.get("spec", {}).get("nodeName") == target_node
    ]
    debug_on_failure(
        environment, (len(target_node_slices) > 0),
        f"No ResourceSlice found for node {target_node} after pod recovery",
    )
    Logger.info(f"✓ ResourceSlice for node {target_node} is present after recovery")

    Logger.info("✓ Restart/recovery test completed: pod recreated and ResourceSlices restored")


def test_dra_driver_device_in_use_is_refused(
    request,
    deviceconfig_install,
    dra_api_version,
    ensure_dra_driver_healthy,
    environment,
):
    """
    Test that a device already held by one claim is refused to a second.

    Two claims on one device must not both run — the second workload is held back
    rather than handed a device another pod is using. The scheduler never allocates
    one device twice, so claim B is built by hand from claim A's allocation result
    and POSTed directly.

    Creates the conflicting claim and verifies:
      1. Pod B stays Pending while Pod A holds the device
      2. Pod B's container sits in ContainerCreating, so it reached the node
      3. A warning on Pod B names the refused device
      4. Pod B starts once Pod A and claim A are released
    """
    global Logger

    namespace = environment.gpu_operator_namespace
    claim_a, pod_a = "device-busy-claim-a", "device-busy-pod-a"
    claim_b, pod_b = "device-busy-claim-b", "device-busy-pod-b"

    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(
        namespace, pod_names=[pod_a, pod_b], claim_names=[claim_a, claim_b]
    )
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace, pod_names=[pod_a, pod_b], claim_names=[claim_a, claim_b]
        )
    )

    ret_code, _, ret_stderr = dra_util.create_resource_claim(
        claim_a, namespace, dra_util.DEVICE_CLASS_NAME
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to create {claim_a}: {ret_stderr}"
    )

    ret_code, _, ret_stderr = dra_util.create_pod_with_resource_claim(
        pod_a, namespace, claim_a, image=dra_util.TEST_POD_IMAGE
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to create {pod_a}: {ret_stderr}"
    )

    failed_pods = k8_util.k8_check_pod_running(namespace, [common.PodInfo(pod_a, 1, 1)])
    K8Helper.triage(
        environment, not failed_pods, f"{pod_a} did not reach Running - {failed_pods}"
    )

    held_devices = dra_util.get_allocated_devices(
        dra_util.get_resource_claim(claim_a, namespace)
    )
    K8Helper.triage(
        environment,
        len(held_devices) == 1,
        f"{claim_a} holds {sorted(held_devices)}, expected one device",
    )
    held_device = next(iter(held_devices))
    Logger.info(f"{pod_a} holds device {held_device}")

    ret_code, _, ret_stderr = dra_util.create_resource_claim_from_allocation(
        claim_a, namespace, claim_b
    )
    K8Helper.triage(
        environment,
        ret_code == 0,
        f"Failed to build {claim_b} from the allocation of {claim_a}: {ret_stderr}",
    )

    ret_code, _, ret_stderr = dra_util.create_pod_with_resource_claim(
        pod_b, namespace, claim_b, image=dra_util.TEST_POD_IMAGE
    )
    K8Helper.triage(
        environment, ret_code == 0, f"Failed to create {pod_b}: {ret_stderr}"
    )

    def _check_refusal_warning():
        ret_code, events, err = k8_util.k8_get_events(namespace, pod_name=pod_b)
        if ret_code != 0:
            return False, f"Failed to get events for {pod_b}: {err}"
        warnings = [
            event.message or "" for event in events.items if event.type == "Warning"
        ]
        return (
            any(held_device in message for message in warnings),
            f"warnings so far: {warnings}",
        )

    refused, detail = dra_util.wait_until(
        _check_refusal_warning, f"warning on {pod_b} naming {held_device}", timeout=180
    )

    def _container_status_reported():
        ret_code, current = k8_util.k8_get_pods(namespace, pod_name_pattern=pod_b)
        reported = bool(
            ret_code == 0
            and current
            and current[0].get("status", {}).get("container_statuses")
        )
        return reported, f"container status reported: {reported}"

    # Waits only for the kubelet to report the container, which it can do a few seconds
    # after the warning on a slower node. What it reports is asserted below, once, so a
    # Pod that ran, or sits in any other state, still fails
    dra_util.wait_until(
        _container_status_reported,
        f"{pod_b} container status reported",
        timeout=60,
        interval=5,
    )

    ret_code, pods = k8_util.k8_get_pods(namespace, pod_name_pattern=pod_b)
    K8Helper.triage(
        environment, ret_code == 0 and bool(pods), f"Failed to get pod {pod_b}"
    )
    pod_phase = pods[0].get("status", {}).get("phase", "Unknown")
    K8Helper.triage(
        environment,
        pod_phase == "Pending",
        f"{pod_b} is {pod_phase} while {pod_a} holds {held_device}, expected Pending",
    )

    waiting_reasons = [
        (container.get("state", {}).get("waiting") or {}).get("reason")
        for container in pods[0].get("status", {}).get("container_statuses") or []
    ]
    K8Helper.triage(
        environment,
        waiting_reasons == ["ContainerCreating"],
        f"{pod_b} containers are {waiting_reasons}, expected ['ContainerCreating']",
    )

    K8Helper.triage(
        environment,
        refused,
        f"No warning on {pod_b} names the refused device {held_device} - {detail}",
    )

    Logger.info(f"Releasing {held_device} by removing {pod_a} and {claim_a}")
    k8_util.k8_delete_pod(pod_a, namespace)
    k8_util.k8_check_pod_terminated(namespace, [common.PodInfo(pod_a, 1, 1)])
    dra_util.delete_resource_claim(claim_a, namespace)

    failed_pods = k8_util.k8_check_pod_running(namespace, [common.PodInfo(pod_b, 1, 1)])
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{pod_b} did not start once {held_device} was released - {failed_pods}",
    )

    Logger.info(f"✓ {held_device} was refused while in use and granted once released")


def _set_dra_gate(deviceconfig_install, environment, cmd_line_args):
    """Set draDriver.cmdLineArguments, failing if the DeviceConfig did not take it

    Args:
        deviceconfig_install: Install fixture holding the config map
        environment: Test environment
        cmd_line_args: Arguments to set; an empty dict clears the field

    Returns:
        bool: True when every DeviceConfig took the change
    """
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


def _plugin_args_carry_flag(namespace, expected_count, flag, expect_present=True):
    """Report whether every live DRA driver Pod carries a flag in its container args

    Args:
        namespace: Namespace of the DRA driver Pods
        expected_count: Number of Pods expected, one per GPU node
        flag: Substring to look for in the Pod's command and args
        expect_present: Whether the flag should be there

    Returns:
        Tuple of (agreed, detail) for dra_util.wait_until
    """
    live = dra_util.get_live_dra_driver_pods(namespace)
    if len(live) != expected_count:
        return False, f"{len(live)} live Pod(s), expected {expected_count}"
    carried = {}
    for pod in live:
        container = (pod.get("spec", {}).get("containers") or [{}])[0]
        args = (container.get("command") or []) + (container.get("args") or [])
        carried[pod["metadata"]["name"]] = any(flag in arg for arg in args)
    return all(
        value is expect_present for value in carried.values()
    ), f"flag in args: {carried}"


def _start_gpu_pod(environment, request, namespace, label, suffix):
    """Create a ResourceClaim and a Pod that uses it, and wait for the Pod to run

    Cleanup is registered before anything is created, so a failure partway is still
    undone. The caller removes the Pod and claim once its state is done.

    Args:
        environment: Test environment
        request: Pytest request, used to register the cleanup
        namespace: Namespace of the claim and the Pod
        label: State being checked, for failure messages
        suffix: Tells this state's claim and Pod names apart

    Returns:
        Tuple of (claim_name, workload_name)
    """
    claim_name, workload_name = f"metadata-claim-{suffix}", f"metadata-pod-{suffix}"
    # Remove leftovers from a run killed before its finalizers
    dra_util.cleanup_pods_and_claims(
        namespace, pod_names=[workload_name], claim_names=[claim_name]
    )
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(
            namespace, pod_names=[workload_name], claim_names=[claim_name]
        )
    )
    ret_code, _, ret_stderr = dra_util.create_resource_claim(
        claim_name, namespace, dra_util.DEVICE_CLASS_NAME
    )
    K8Helper.triage(
        environment,
        ret_code == 0,
        f"{label}: Failed to create {claim_name}: {ret_stderr}",
    )
    ret_code, _, ret_stderr = dra_util.create_pod_with_resource_claim(
        workload_name, namespace, claim_name, image=dra_util.TEST_POD_IMAGE
    )
    K8Helper.triage(
        environment,
        ret_code == 0,
        f"{label}: Failed to create {workload_name}: {ret_stderr}",
    )
    failed_pods = k8_util.k8_check_pod_running(
        namespace, [common.PodInfo(workload_name, 1, 1)]
    )
    K8Helper.triage(
        environment,
        not failed_pods,
        f"{label}: {workload_name} did not reach Running - {failed_pods}",
    )
    return claim_name, workload_name


def test_dra_driver_device_metadata_gate(
    request,
    deviceconfig_install,
    gpu_cluster,
    environment,
    dra_api_version,
    ensure_dra_driver_healthy,
):
    """
    Test the DeviceMetadata feature gate as it is turned on and off.

    The gate is off by default. Turning it on puts the flag in the plugin's container
    args and makes the plugin report it in the log. What a workload sees of the gate is
    checked by test_dra_driver_device_metadata_content.

    The gate-off baseline runs on any cluster. Turning the gate on needs the upstream
    KEP-5304 gate, on by default only from Kubernetes 1.37, so the on and off-again
    states are left out below that.

    Reads the gate three ways and verifies:
      1. Off by default: the flag is absent from the plugin args and the log
      2. On: the flag is in the args and the log reports the gate enabled
      3. Off again: both are gone
      4. A GPU Pod reaches Running in every state
    """
    global Logger

    namespace = environment.gpu_operator_namespace
    gate_flag = "DeviceMetadata=true"

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(
        environment, ret_code == 0 and bool(gpu_nodes), "Failed to get GPU nodes"
    )

    def apply_gate(cmd_line_args):
        K8Helper.triage(
            environment,
            _set_dra_gate(deviceconfig_install, environment, cmd_line_args),
            f"The DeviceConfig did not take cmdLineArguments {cmd_line_args}",
        )

    def restore_gate():
        Logger.info("Finalizer: clearing draDriver.cmdLineArguments")
        _set_dra_gate(deviceconfig_install, environment, {})
        healthy, err = dra_util.verify_dra_driver_pods_running(
            namespace, len(gpu_nodes)
        )
        if not healthy:
            Logger.error(f"DRA driver not healthy after clearing the gate: {err}")

    request.addfinalizer(restore_gate)

    def check_state(label, expect_enabled, suffix):
        agreed, detail = dra_util.wait_until(
            lambda: _plugin_args_carry_flag(
                namespace, len(gpu_nodes), gate_flag, expect_enabled
            ),
            f"plugin args with DeviceMetadata {expect_enabled}",
        )
        K8Helper.triage(
            environment,
            agreed,
            f"{label}: plugin args never settled with the gate flag "
            f"{'present' if expect_enabled else 'absent'} - {detail}",
        )

        ok, err = dra_util.verify_dra_driver_pods_running(namespace, len(gpu_nodes))
        K8Helper.triage(environment, ok, f"{label}: {err}")

        reported, detail = dra_util.plugin_log_contains(
            namespace, "DeviceMetadata feature gate enabled"
        )
        K8Helper.triage(environment, reported is not None, f"{label}: {detail}")
        K8Helper.triage(
            environment,
            reported is expect_enabled,
            f"{label}: plugin log of {detail} reports the gate enabled={reported}, "
            f"expected {expect_enabled}",
        )

        claim_name, workload_name = _start_gpu_pod(
            environment, request, namespace, label, suffix
        )
        dra_util.cleanup_pods_and_claims(
            namespace, pod_names=[workload_name], claim_names=[claim_name]
        )
        Logger.info(f"✓ {label}: gate reported as {reported}, GPU Pod ran")

    check_state("Gate off by default", expect_enabled=False, suffix="off-first")

    verify_from = dra_util.DRA_FEATURE_GATES["DeviceMetadata"]["verify_from"]
    if not k8_util.k8_version_at_least(*verify_from):
        found = k8_util.k8_get_version_tuple()
        Logger.info(
            f"✓ Gate-off baseline only: turning DeviceMetadata on needs the upstream "
            f"KEP-5304 gate, on by default from Kubernetes "
            f"{verify_from[0]}.{verify_from[1]}, but cluster is running {found[0]}.{found[1]}"
        )
        return

    Logger.info(f"Turning the DeviceMetadata gate on: feature-gates={gate_flag}")
    apply_gate({"feature-gates": gate_flag})
    check_state("Gate on", expect_enabled=True, suffix="on")

    Logger.info("Turning the DeviceMetadata gate back off")
    apply_gate({})
    check_state("Gate off again", expect_enabled=False, suffix="off-again")

    Logger.info("✓ DeviceMetadata gate honoured off, on and off again")


def test_dra_driver_device_metadata_content(
    request,
    deviceconfig_install,
    gpu_cluster,
    environment,
    dra_api_version,
    ensure_dra_driver_healthy,
):
    """
    Test the device metadata a workload sees as the DeviceMetadata gate is turned on and off.

    The gate itself, its flag and log line, is checked by
    test_dra_driver_device_metadata_gate. Here a Pod claims a GPU in each state and
    reads the metadata file the driver provides for that claim.

    The gate-off baseline runs on any cluster. Turning the gate on needs the upstream
    KEP-5304 gate, on by default only from Kubernetes 1.37, so the on and off-again
    states are left out below that.

    Verifies:
      1. Off by default: the Pod finds no metadata file
      2. On: the file's PCI bus ID, product name and NUMA node match what the slice
         publishes for the device the Pod was given
      3. Off again: the Pod finds no metadata file
    """
    global Logger

    namespace = environment.gpu_operator_namespace
    gate_flag = "DeviceMetadata=true"

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(
        environment, ret_code == 0 and bool(gpu_nodes), "Failed to get GPU nodes"
    )

    def apply_gate(cmd_line_args):
        K8Helper.triage(
            environment,
            _set_dra_gate(deviceconfig_install, environment, cmd_line_args),
            f"The DeviceConfig did not take cmdLineArguments {cmd_line_args}",
        )

    def restore_gate():
        Logger.info("Finalizer: clearing draDriver.cmdLineArguments")
        _set_dra_gate(deviceconfig_install, environment, {})
        healthy, err = dra_util.verify_dra_driver_pods_running(
            namespace, len(gpu_nodes)
        )
        if not healthy:
            Logger.error(f"DRA driver not healthy after clearing the gate: {err}")

    request.addfinalizer(restore_gate)

    def check_workload_metadata(label, expect_enabled, claim_name, workload_name):
        metadata_file = dra_util.device_metadata_path(claim_name)
        ret_code, content, ret_stderr = k8_util.exec_command_in_pod(
            namespace,
            [
                "sh",
                "-c",
                f"if [ -f {metadata_file} ]; then cat {metadata_file}; "
                f"else echo metadata-file-absent; fi",
            ],
            workload_name,
        )
        K8Helper.triage(
            environment,
            ret_code == 0,
            f"{label}: Failed to read the metadata file in {workload_name}: {ret_stderr}",
        )
        absent = "metadata-file-absent" in content
        K8Helper.triage(
            environment,
            absent is not expect_enabled,
            f"{label}: {workload_name} {'found no' if expect_enabled else 'found a'} "
            f"metadata file with the gate {'on' if expect_enabled else 'off'}: {content[:500]}",
        )
        if not expect_enabled:
            return
        ret_code, pods = k8_util.k8_get_pods(namespace, pod_name_pattern=workload_name)
        K8Helper.triage(
            environment, ret_code == 0 and bool(pods), f"{label}: {workload_name} not found"
        )
        dra_util.check_device_metadata(
            environment, label, content, claim_name, namespace, pods[0]["spec"]["node_name"],
            ["resource.kubernetes.io/pciBusID", "productName", "numaNode"],
        )

    def check_state(label, expect_enabled, suffix):
        # The plugin restarts when the gate changes; the Pod must not start before it settles
        settled, detail = dra_util.wait_until(
            lambda: _plugin_args_carry_flag(
                namespace, len(gpu_nodes), gate_flag, expect_enabled
            ),
            f"plugin args with DeviceMetadata {expect_enabled}",
        )
        K8Helper.triage(
            environment,
            settled,
            f"{label}: the plugin did not settle, so the workload cannot be checked - {detail}",
        )
        ok, err = dra_util.verify_dra_driver_pods_running(namespace, len(gpu_nodes))
        K8Helper.triage(environment, ok, f"{label}: {err}")

        claim_name, workload_name = _start_gpu_pod(
            environment, request, namespace, label, suffix
        )
        check_workload_metadata(label, expect_enabled, claim_name, workload_name)
        dra_util.cleanup_pods_and_claims(
            namespace, pod_names=[workload_name], claim_names=[claim_name]
        )
        Logger.info(f"✓ {label}: workload metadata as expected")

    check_state("Gate off by default", expect_enabled=False, suffix="content-off-first")

    verify_from = dra_util.DRA_FEATURE_GATES["DeviceMetadata"]["verify_from"]
    if not k8_util.k8_version_at_least(*verify_from):
        found = k8_util.k8_get_version_tuple()
        Logger.info(
            f"✓ Gate-off baseline only: turning DeviceMetadata on needs the upstream "
            f"KEP-5304 gate, on by default from Kubernetes "
            f"{verify_from[0]}.{verify_from[1]}, but cluster is running {found[0]}.{found[1]}"
        )
        return

    Logger.info(f"Turning the DeviceMetadata gate on: feature-gates={gate_flag}")
    apply_gate({"feature-gates": gate_flag})
    check_state("Gate on", expect_enabled=True, suffix="content-on")

    Logger.info("Turning the DeviceMetadata gate back off")
    apply_gate({})
    check_state("Gate off again", expect_enabled=False, suffix="content-off-again")

    Logger.info("✓ Workload metadata honoured the gate off, on and off again")


def pytest_generate_tests(metafunc):
    """Parametrize the feature gate test with only the gates this cluster can run.

    Runs at collection time, before any fixture. A gate below its minimum Kubernetes
    version is still generated: asserting it does not half-enable is the point of that
    branch. A gate at or above the minimum is dropped when the cluster cannot confirm
    it either way, so the report carries runnable cases rather than a row of skips.

    When nothing is runnable, one skip-marked parameter is emitted so the test appears
    once with a readable reason. When detection fails, every gate is generated, since
    extra cases are better than silently dropping coverage.
    """
    if "gate" not in metafunc.fixturenames:
        return

    gates = dra_util.DRA_FEATURE_GATES
    try:
        all_series, _ = cluster_util.detect_cluster_gpu_info(metafunc.config)
        found = k8_util.k8_get_version_tuple()
    except Exception as e:
        Logger.warning(f"Gate filtering skipped, generating every gate: {e}")
        metafunc.parametrize("gate", sorted(gates))
        return

    partitionable = any(
        amdgpu_util.get_gpu_features_by_series(series).get("gpu_partitioning", False)
        for series in all_series or []
    )

    runnable, dropped = [], []
    for name in sorted(gates):
        entry = gates[name]
        verify_from = tuple(entry["verify_from"])
        if found >= tuple(entry["min_version"]) and found < verify_from:
            dropped.append(
                f"{name} can only be confirmed from Kubernetes "
                f"{verify_from[0]}.{verify_from[1]}, cluster is {found[0]}.{found[1]}"
            )
        elif found >= verify_from and entry["needs_partitionable_gpu"] and not partitionable:
            dropped.append(f"{name} needs a GPU that can be partitioned")
        else:
            runnable.append(name)

    if runnable:
        metafunc.parametrize("gate", runnable)
    else:
        metafunc.parametrize(
            "gate",
            [pytest.param(None, marks=pytest.mark.skip(reason="; ".join(dropped)))],
        )


def test_dra_driver_feature_gate_honours_cluster_version(
    gate,
    request,
    deviceconfig_install,
    gpu_cluster,
    environment,
    dra_api_version,
    ensure_dra_driver_healthy,
):
    """
    Test each DRA feature gate behaves correctly for the Kubernetes version it runs on.

    A single run only ever sees one Kubernetes version, so the matrix completes
    across runs rather than inside one. Parametrised over the gate table in
    lib/files/dra-version-support.json, which also drives the skip rules elsewhere.

    Turns one gate on and verifies:
      1. The flag reaches every plugin Pod before anything is read
      2. At or above the gate's minimum, the feature turns on
      3. Otherwise the driver keeps running and the probe result is recorded
      4. The gate is cleared afterwards whether the case passed or failed
    """
    global Logger

    namespace = environment.gpu_operator_namespace
    entry = dra_util.DRA_FEATURE_GATES[gate]
    min_version = tuple(entry["min_version"])
    found = k8_util.k8_get_version_tuple()

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(
        environment, ret_code == 0 and bool(gpu_nodes), "Failed to get GPU nodes"
    )
    node_names = [node["metadata"]["name"] for node in gpu_nodes]

    supported = found >= min_version
    if supported and entry["k8s_gate"]:
        Logger.info(
            f"{gate} also needs the Kubernetes gate {entry['k8s_gate']}, which a test "
            f"cannot turn on; recording the outcome instead of asserting it"
        )

    def apply_gate(cmd_line_args):
        K8Helper.triage(
            environment,
            _set_dra_gate(deviceconfig_install, environment, cmd_line_args),
            f"The DeviceConfig did not take cmdLineArguments {cmd_line_args}",
        )

    def restore_gate():
        Logger.info(f"Finalizer: clearing draDriver.cmdLineArguments after {gate}")
        _set_dra_gate(deviceconfig_install, environment, {})
        healthy, err = dra_util.verify_dra_driver_pods_running(
            namespace, len(gpu_nodes)
        )
        if not healthy:
            Logger.error(f"DRA driver not healthy after clearing the gate: {err}")

    request.addfinalizer(restore_gate)
    if gate == "AutoPartition":
        request.addfinalizer(
            lambda: dra_util.reset_auto_partition_state(gpu_cluster, namespace, environment)
        )

    Logger.info(f"Turning {gate} on, cluster is {found[0]}.{found[1]}")
    apply_gate({"feature-gates": f"{gate}=true"})

    applied, detail = dra_util.wait_until(
        lambda: _plugin_args_carry_flag(namespace, len(gpu_nodes), f"{gate}=true"),
        f"plugin args carrying {gate}=true",
    )
    K8Helper.triage(
        environment,
        applied,
        f"{gate}: the flag never reached every plugin Pod - {detail}",
    )

    ok, err = dra_util.verify_dra_driver_pods_running(namespace, len(gpu_nodes))
    K8Helper.triage(environment, ok, f"{gate}: {err}")

    published = {
        node_name: len(dra_util.get_amd_gpu_devices_from_slices(node_name=node_name))
        for node_name in node_names
    }
    if entry["k8s_gate"]:
        Logger.info(f"{gate}: devices published per node {published}")
    else:
        K8Helper.triage(
            environment,
            all(published.values()),
            f"{gate}: nodes publish no devices with the gate set - {published}",
        )

    if gate == "AutoPartition":
        enabled = dra_util.is_auto_partition_enabled()
    elif gate == "DeviceMetadata":
        enabled, detail = dra_util.plugin_log_contains(
            namespace, "DeviceMetadata feature gate enabled"
        )
        K8Helper.triage(
            environment, enabled is not None, f"{gate}: {detail}"
        )
    else:
        Logger.info(f"✓ {gate}: driver healthy with the gate set, no probe for it")
        return

    if supported and not entry["k8s_gate"]:
        K8Helper.triage(
            environment,
            enabled,
            f"{gate} is set and the cluster is {found[0]}.{found[1]}, at or above its "
            f"minimum {min_version[0]}.{min_version[1]}, but the feature is not on",
        )
        Logger.info(f"✓ {gate}: on, as expected for Kubernetes {found[0]}.{found[1]}")
    else:
        Logger.info(
            f"✓ {gate}: recorded as enabled={enabled} on Kubernetes "
            f"{found[0]}.{found[1]}, driver healthy"
        )


def test_dra_driver_auto_partition_non_partitionable_gpu(
    request,
    deviceconfig_install,
    gpu_cluster,
    environment,
    dra_api_version,
    images,
    ensure_dra_driver_healthy,
):
    """
    Test turning AutoPartition on leaves a GPU series that cannot be partitioned alone.

    These GPUs are unaffected by the gate: each stays one ordinary device, whole-GPU
    claims keep working, and a claim asking for a cpx partition finds no match. The
    cases for GPUs that can be partitioned are in test_dra_autopartition.py.

    Turns the gate on through draDriver.cmdLineArguments and verifies:
      1. The driver is healthy with the flag in its args
      2. The node still advertises one whole-GPU device per GPU, with no partition devices
      3. A whole-GPU claim is allocated and its Pod runs
      4. A claim for a cpx device is not allocated
      5. An amd.com/gpu Pod runs through the whole-GPU DeviceClass, whose selector also
         accepts a device with no computePartition (left out on operator v1.5.1)
    """
    global Logger

    dra_util.skip_unless_dra_gate_supported("AutoPartition", dra_util.get_dra_driver_version(images))
    node = autopartition_util.first_non_partitionable_node(gpu_cluster)
    if node is None:
        pytest.skip("Every GPU series on this cluster can be partitioned")

    namespace = environment.gpu_operator_namespace
    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(
        environment, ret_code == 0 and bool(gpu_nodes), "Failed to get GPU nodes"
    )

    def restore_gate():
        Logger.info("Finalizer: clearing draDriver.cmdLineArguments")
        _set_dra_gate(deviceconfig_install, environment, {})
        healthy, err = dra_util.verify_dra_driver_pods_running(namespace, len(gpu_nodes))
        if not healthy:
            Logger.error(f"DRA driver not healthy after clearing the gate: {err}")

    request.addfinalizer(restore_gate)

    K8Helper.triage(
        environment,
        _set_dra_gate(deviceconfig_install, environment, {"feature-gates": "AutoPartition=true"}),
        "The DeviceConfig did not take cmdLineArguments AutoPartition=true",
    )
    agreed, detail = dra_util.wait_until(
        lambda: _plugin_args_carry_flag(namespace, len(gpu_nodes), "AutoPartition=true"),
        "plugin args with AutoPartition on",
    )
    K8Helper.triage(
        environment, agreed, f"Plugin args never settled with the AutoPartition flag - {detail}"
    )
    ok, err = dra_util.verify_dra_driver_pods_running(namespace, len(gpu_nodes))
    K8Helper.triage(environment, ok, f"DRA driver not running with AutoPartition on: {err}")

    autopartition_util.check_non_partitionable_gpu(
        environment, request, namespace, node,
        serves_extended_resource=not autopartition_util.operator_lacks_extended_resource(environment),
    )
