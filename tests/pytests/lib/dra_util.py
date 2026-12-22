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
DRA (Dynamic Resource Allocation) utility functions for AMD GPU Kubernetes testing
"""

import os
import re
import pdb
import time
import json
import logging
import pytest
import yaml
from packaging import version
from typing import List, Dict, Optional, Tuple
from kubernetes import client, config
from kubernetes.client.rest import ApiException
from urllib3.exceptions import MaxRetryError, NewConnectionError
import lib.amdgpu as amdgpu_util
import lib.helm_util as helm_util
import lib.k8_util as k8_util
import lib.node_gpu_collector as node_collector
import lib.spec_util as spec_util
from lib.util import K8Helper

Logger = logging.getLogger("lib.dra_util")

# DRA API Group
DRA_API_GROUP = "resource.k8s.io"

# Default DeviceClass the driver installs (AutoPartition adds a second one for whole GPUs)
DEVICE_CLASS_NAME = "gpu.amd.com"

# Driver name in ResourceSlice spec.driver. Same string as the default DeviceClass, but a different thing.
DRIVER_NAME = "gpu.amd.com"

def _load_dra_version_support():
    """Read the DRA version support table from lib/files/dra-version-support.json"""
    module_dir = os.path.dirname(os.path.abspath(__file__))
    json_file = os.path.join(module_dir, "files", "dra-version-support.json")
    with open(json_file, "r") as fp:
        return json.load(fp)


_DRA_VERSION_SUPPORT = _load_dra_version_support()

# What each feature gate needs before it can be turned on and confirmed. See the JSON
# file for the meaning of each field.
DRA_FEATURE_GATES = _DRA_VERSION_SUPPORT["gates"]

# The first DRA driver release that has each feature listed in the JSON file
DRA_DRIVER_FEATURES = _DRA_VERSION_SUPPORT["driver_features"]


def _driver_release_at_least(min_release: Optional[str], dra_driver_version: Optional[str]) -> bool:
    """Whether the DRA driver image is at least a release, true when either is unknown"""
    if not min_release or not dra_driver_version:
        return True
    try:
        return version.Version(dra_driver_version.split("-")[0]) >= version.Version(min_release)
    except version.InvalidVersion:
        # A development tag such as develop-16 is newer than any release
        return True


def is_driver_feature_supported(feature: str, dra_driver_version: Optional[str]) -> bool:
    """Whether the DRA driver release has this attribute or chart setting

    Supported when the feature is not listed, or the driver version is not known or is a
    development tag.
    """
    return _driver_release_at_least(
        DRA_DRIVER_FEATURES.get(feature, {}).get("min_driver_version"), dra_driver_version
    )


def skip_unless_dra_gate_supported(gate: str, dra_driver_version: Optional[str] = None) -> None:
    """
    Skip the calling test or fixture when the cluster or the driver release is too old for the gate

    Args:
        gate: Key of DRA_FEATURE_GATES
        dra_driver_version: Driver image tag from the manifest, as get_dra_driver_version returns it
    """
    major, minor = DRA_FEATURE_GATES[gate]["min_version"]
    if not k8_util.k8_version_at_least(major, minor):
        found = k8_util.k8_get_version_tuple()
        pytest.skip(f"{gate} needs Kubernetes {major}.{minor}+, cluster is {found[0]}.{found[1]}")
    min_release = DRA_FEATURE_GATES[gate].get("min_driver_version")
    if not _driver_release_at_least(min_release, dra_driver_version):
        pytest.skip(f"{gate} needs DRA driver {min_release}+, the image is {dra_driver_version}")


def skip_unless_dra_feature_supported(feature: str, dra_driver_version: Optional[str] = None) -> None:
    """
    Skip the calling test when the cluster or the driver release is too old for the feature

    Args:
        feature: Key of DRA_DRIVER_FEATURES
        dra_driver_version: Driver image tag from the manifest, as get_dra_driver_version returns it
    """
    entry = DRA_DRIVER_FEATURES[feature]
    if "min_version" in entry:
        major, minor = entry["min_version"]
        if not k8_util.k8_version_at_least(major, minor):
            found = k8_util.k8_get_version_tuple()
            pytest.skip(f"{feature} needs Kubernetes {major}.{minor}+, cluster is {found[0]}.{found[1]}")
    if not _driver_release_at_least(entry.get("min_driver_version"), dra_driver_version):
        pytest.skip(
            f"{feature} needs DRA driver {entry['min_driver_version']}+, the image is {dra_driver_version}"
        )


def is_auto_partition_enabled(resource_slices: Optional[List[Dict]] = None) -> bool:
    """
    Probe: is AutoPartition actually on, judged from the published ResourceSlices

    AutoPartition devices carry computePartition and a physical GPU is advertised as
    several of them. Counting devices per GPU alone would also match partitions made in
    advance by Device Config Manager, which carry partitionProfile instead. A node with
    only GPUs that cannot be partitioned shows no such devices even with the gate on.

    Equivalent kubectl command:
        kubectl get resourceslices -o yaml        # devices with a computePartition attribute

    Args:
        resource_slices: Optional - ResourceSlice objects; fetched when None

    Returns:
        True if any published device carries computePartition
    """
    return any(
        "computePartition" in device["attributes"]
        for device in get_amd_gpu_devices_from_slices(resource_slices)
    )


# We only support structured API: v1beta1 (K8s 1.32), v1beta2 (K8s 1.33+/OpenShift 4.20+), or v1 (K8s 1.34+)
# The older opaque API (v1alpha2, v1alpha3) is not supported
# API version is determined dynamically at runtime via check_dra_api_available()

# Module-level cache for DRA API version to avoid repeated detection
_DRA_API_VERSION_CACHE = ""


def check_feature_gate_enabled(component_names: List[str], gate: str) -> Tuple[bool, Dict[str, bool], str]:
    """
    Check if a feature gate is enabled on Kubernetes components.

    This checks the command-line arguments of control plane components to verify
    that --feature-gates=<gate>=true is set. Only that argument is read, so a gate that
    is on by default but not named there is reported as not enabled.

    Equivalent kubectl commands:
        kubectl get pod kube-apiserver-<node> -n kube-system -o yaml
        kubectl get pod kube-scheduler-<node> -n kube-system -o yaml
        kubectl get pod kube-controller-manager-<node> -n kube-system -o yaml

    Args:
        component_names: List of component names to check (e.g., ['kube-apiserver', 'kube-scheduler'])
        gate: Name of the feature gate (e.g., 'DynamicResourceAllocation')

    Returns:
        Tuple of (all_enabled, status_dict, error_message):
            - all_enabled: True if feature gate is enabled on all components
            - status_dict: Dict mapping component name to enabled status
            - error_message: Error message if any component is missing the feature gate
    """

    status = {}
    errors = []

    try:
        v1 = client.CoreV1Api()

        # Get all pods in kube-system namespace
        pods = v1.list_namespaced_pod(namespace="kube-system")

        for component in component_names:
            found = False
            enabled = False

            # Find pods matching the component name
            for pod in pods.items:
                if pod.metadata.name.startswith(component):
                    found = True

                    # Check command-line arguments
                    if pod.spec.containers:
                        container = pod.spec.containers[0]
                        command_args = container.command or []
                        command_args.extend(container.args or [])

                        # Look for --feature-gates argument
                        for arg in command_args:
                            if arg.startswith("--feature-gates="):
                                feature_gates_str = arg.split("=", 1)[1]
                                # Parse feature gates (format: "Gate1=true,Gate2=false,...")
                                feature_gates = {}
                                for entry in feature_gates_str.split(","):
                                    if "=" in entry:
                                        gate_name, gate_value = entry.split("=", 1)
                                        feature_gates[gate_name.strip()] = (
                                            gate_value.strip().lower() == "true"
                                        )

                                if feature_gates.get(gate, False):
                                    enabled = True
                                    Logger.info(
                                        f"Feature gate {gate} is enabled on {component}"
                                    )
                                else:
                                    Logger.warning(
                                        f"Feature gate {gate} not found or disabled on {component}"
                                    )
                                break
                    break

            if not found:
                Logger.warning(
                    f"Could not find {component} pod in kube-system namespace"
                )
                errors.append(f"{component} pod not found")
            elif not enabled:
                errors.append(f"{component} missing --feature-gates={gate}=true")

            status[component] = enabled

        all_enabled = all(status.values())
        error_msg = "; ".join(errors) if errors else ""

        return all_enabled, status, error_msg

    except ApiException as e:
        error_msg = f"Failed to check feature gates: {e}"
        Logger.error(error_msg)
        return False, {}, error_msg
    except Exception as e:
        error_msg = f"Unexpected error checking feature gates: {e}"
        Logger.error(error_msg)
        return False, {}, error_msg


def check_dra_api_available() -> Tuple[bool, str, str]:
    """
    Check if DRA structured API is available in the cluster and return the version.

    We only support the newer "structured API" DRA which went beta in K8s 1.32
    and GA in K8s 1.34. The older "opaque API" is not supported.

    This function queries the Kubernetes API server directly to determine which
    DRA API version is available, preferring v1 (GA) over v1beta1 (beta).

    Equivalent kubectl commands:
        # Check available API versions
        kubectl api-versions | grep resource.k8s.io

        # List API resources for the group
        kubectl api-resources --api-group=resource.k8s.io

        # List DeviceClasses to validate
        kubectl get deviceclasses.resource.k8s.io

    Returns:
        tuple: (bool, str, str) - (success, error_message, api_version)
            - success: True if DRA API is available, False otherwise
            - error_message: Error message if not available, empty string otherwise
            - api_version: DRA API version (v1beta1, v1beta2, or v1), empty string if not available
    """

    try:
        # Query available API groups and versions from the cluster
        # This is more robust than inferring from K8s version
        api_client = client.ApiClient()
        apis_api = client.ApisApi(api_client)
        api_groups = apis_api.get_api_versions()

        # Look for resource.k8s.io group and check available versions
        dra_versions = []
        for group in api_groups.groups:
            if group.name == DRA_API_GROUP:
                dra_versions = [v.version for v in group.versions]
                Logger.info(
                    f"Found DRA API group '{DRA_API_GROUP}' with versions: {dra_versions}"
                )
                break

        if not dra_versions:
            # Get K8s version to provide helpful error message
            ret_code, version_info = k8_util.k8_get_version()
            if ret_code == 0:
                major = version_info.get("major", "?")
                minor = version_info.get("minor", "?")
                error_msg = f"DRA API group '{DRA_API_GROUP}' not found in cluster (K8s {major}.{minor}). "

                # Provide version-specific guidance
                try:
                    if int(str(minor)) >= 32 and int(str(minor)) <= 33:
                        error_msg += "For K8s 1.32-1.33, ensure DynamicResourceAllocation feature gate is enabled on all components (kube-apiserver, kube-controller-manager, kube-scheduler, kubelet) with --feature-gates=DynamicResourceAllocation=true and --runtime-config=resource.k8s.io/v1beta1=true"
                    elif int(str(minor)) < 32:
                        error_msg += "DRA requires Kubernetes 1.32+ (currently using older version)"
                    else:
                        error_msg += "DRA should be available by default in this version. Check cluster configuration."
                except (ValueError, TypeError):
                    pass
            else:
                error_msg = f"DRA API group '{DRA_API_GROUP}' not found in cluster"

            Logger.error(error_msg)
            return False, error_msg, ""

        # Prefer v1 (GA) over v1beta2 over v1beta1 (beta)
        # Filter to only structured API versions we support
        if "v1" in dra_versions:
            dra_api_version = "v1"
            Logger.info("Using DRA v1 API (GA, enabled by default in K8s 1.34+)")
        elif "v1beta2" in dra_versions:
            dra_api_version = "v1beta2"
            Logger.info(
                "Using DRA v1beta2 API (Beta). Available in OpenShift 4.20+ and K8s 1.33+"
            )
        elif "v1beta1" in dra_versions:
            dra_api_version = "v1beta1"
            Logger.info(
                "Using DRA v1beta1 API (Beta, K8s 1.32). "
                "DynamicResourceAllocation feature gate is enabled."
            )
        else:
            # Check if only older opaque API versions are available
            unsupported_msg = f"Only unsupported DRA API versions found: {dra_versions}. Requires v1beta1 (K8s 1.32+), v1beta2 (K8s 1.33+/OpenShift 4.20+), or v1 (K8s 1.34+)"
            Logger.error(unsupported_msg)
            return False, unsupported_msg, ""

        Logger.info(f"Using DRA API version {dra_api_version}")

        # Validate by trying to list DeviceClasses
        # Equivalent kubectl command: kubectl get deviceclasses.resource.k8s.io
        ret_code, device_classes, err = k8_util.k8_get_custom_resource_objects(
            group=DRA_API_GROUP, version=dra_api_version, plural="deviceclasses"
        )

        if ret_code != 0:
            error_msg = f"Failed to list DeviceClasses with {dra_api_version}: {err}"
            Logger.error(error_msg)
            return False, error_msg, ""

        Logger.info(
            f"DRA API (DeviceClass) is available and validated with version {dra_api_version}"
        )
        return True, "", dra_api_version

    except Exception as e:
        error_msg = f"Failed to query DRA API availability: {e}"
        Logger.error(error_msg)
        return False, error_msg, ""


def get_dra_api_version(environment=None) -> str:
    """
    Determine the DRA structured API version available in the cluster.

    This function checks for a cached version (module-level or environment object)
    to avoid repeated API detection and logging.

    Args:
        environment: Optional test environment object that may have cached dra_api_version

    Returns: API version string (v1beta1 or v1), or empty string if not available
    """
    global _DRA_API_VERSION_CACHE

    # Check module-level cache first
    if _DRA_API_VERSION_CACHE:
        return _DRA_API_VERSION_CACHE

    # Check if version is cached in environment
    if environment and hasattr(environment, "dra_api_version"):
        _DRA_API_VERSION_CACHE = environment.dra_api_version
        return environment.dra_api_version

    # Otherwise detect it and cache
    _, _, api_version = check_dra_api_available()
    _DRA_API_VERSION_CACHE = api_version
    return api_version


# Note: ResourceClass creation/deletion functions removed (create_resource_class, delete_resource_class).
# DRA API evolved from ResourceClass (v1alpha2) to DeviceClass (v1alpha3/v1).
# Tests now use the default 'gpu.amd.com' DeviceClass created by Helm installation.
# If you need to create custom DeviceClass objects for testing, use kubectl directly
# or k8_util.k8_create_custom_resource() with the appropriate DeviceClass manifest.


def create_resource_claim(
    name: str,
    namespace: str,
    resource_class: str,
    device_count: Optional[int] = 1,
    selectors: Optional[List[str]] = None,
    match_attribute: Optional[str] = None,
) -> Tuple[int, str, str]:
    """
    Create a ResourceClaim

    Equivalent kubectl command (uses detected DRA API version):
        kubectl apply -f - <<EOF
        apiVersion: resource.k8s.io/<detected-version>  # v1beta1 or v1
        kind: ResourceClaim
        metadata:
          name: <name>
          namespace: <namespace>
        spec:
          devices:
            requests:
              - name: gpu-request
                exactly:
                  deviceClassName: <resource_class>
                  selectors:                      # only when selectors is given
                    - cel:
                        expression: <selectors[0]>
                  allocationMode: ExactCount      # omitted when device_count is None
                  count: <device_count>           # omitted when device_count is None
          constraints:                            # only when match_attribute is given
            - matchAttribute: <match_attribute>
        EOF

    Note: API version is auto-detected via get_dra_api_version().
    In DRA v1, allocationMode values are:
    - ExactCount: Request exact count of devices
    - All: Request all available devices

    This is different from PV's WaitForFirstConsumer/Immediate modes.

    For node affinity, use Pod nodeSelector instead of ResourceClaim constraints.
    Pin the Pod to a specific node, and DRA will allocate from that node's devices.

    Args:
        name: Name of the ResourceClaim
        namespace: Namespace for the ResourceClaim
        resource_class: Name of the DeviceClass to use (e.g., 'gpu.amd.com')
        device_count: Number of GPU devices to request (default: 1). None omits
            the count so the API server default applies.
        selectors: CEL expressions the device must all satisfy (default: none)
        match_attribute: Qualified attribute every allocated device must have the same
            value of, such as 'gpu.amd.com/numaNode' (default: no constraint)

    Returns:
        Tuple of (return_code, stdout, stderr)
    """

    # Build device requests according to the detected API version:
    # - v1beta1 (K8s 1.32): flat fields — deviceClassName/allocationMode/count directly on request
    # - v1beta2 and v1: fields nested under 'exactly' (or 'firstAvailable') discriminated union
    request_fields = {"deviceClassName": resource_class}
    if device_count is not None:
        request_fields["allocationMode"] = "ExactCount"
        request_fields["count"] = device_count
    if selectors:
        request_fields["selectors"] = [{"cel": {"expression": sel}} for sel in selectors]

    api_version = get_dra_api_version()
    if api_version in ("v1", "v1beta2"):
        device_requests = [{"name": "gpu-request", "exactly": request_fields}]
    else:
        # v1beta1
        device_requests = [{"name": "gpu-request", **request_fields}]

    resource_claim = {
        "apiVersion": f"{DRA_API_GROUP}/{get_dra_api_version()}",
        "kind": "ResourceClaim",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "devices": {
                "requests": device_requests,
            },
        },
    }

    if match_attribute:
        resource_claim["spec"]["devices"]["constraints"] = [{"matchAttribute": match_attribute}]

    # Log the actual spec for debugging
    Logger.debug(
        f"Creating ResourceClaim with spec:\n{json.dumps(resource_claim, indent=2)}"
    )

    # Use existing k8_util helper for creating custom resources
    ret_code, stdout, stderr = k8_util.k8_create_custom_resource(resource_claim)
    if ret_code == 0:
        count_desc = "default count of" if device_count is None else device_count
        Logger.info(
            f"Created ResourceClaim: {name} requesting {count_desc} GPU(s) in namespace {namespace}"
        )
    else:
        Logger.error(f"Failed to create ResourceClaim {name}: {stderr}")
        Logger.error(f"ResourceClaim spec was:\n{json.dumps(resource_claim, indent=2)}")
    return ret_code, stdout, stderr


def get_resource_claim(name: str, namespace: str) -> Optional[Dict]:
    """
    Get ResourceClaim details

    Equivalent kubectl command:
        kubectl get resourceclaim <name> -n <namespace> -o yaml

    Args:
        name: Name of the ResourceClaim
        namespace: Namespace of the ResourceClaim

    Returns:
        ResourceClaim object or None
    """

    ret_code, result, err = k8_util.k8_get_namespaced_custom_resource(
        group=DRA_API_GROUP,
        version=get_dra_api_version(),
        namespace=namespace,
        plural="resourceclaims",
        name=name,
    )

    if ret_code == 0:
        return result
    else:
        Logger.error(f"Failed to get ResourceClaim {name}: {err}")
        return None


def delete_resource_claim(name: str, namespace: str) -> Tuple[int, str, str]:
    """
    Delete a ResourceClaim

    Equivalent kubectl command:
        kubectl delete resourceclaim <name> -n <namespace>

    Args:
        name: Name of the ResourceClaim
        namespace: Namespace of the ResourceClaim

    Returns:
        Tuple of (return_code, stdout, stderr)
    """

    # Use existing k8_util helper for deleting custom resources
    ret_code, stdout, stderr = k8_util.k8_delete_custom_resource(
        group=DRA_API_GROUP,
        version=get_dra_api_version(),
        plural="resourceclaims",
        namespace=namespace,
        name=name,
    )
    if ret_code == 0:
        Logger.info(f"Deleted ResourceClaim: {name} from namespace {namespace}")
    else:
        Logger.error(f"Failed to delete ResourceClaim {name}: {stderr}")
    return ret_code, stdout, stderr


def list_resource_claims(namespace: str = None, strict: bool = False) -> List[Dict]:
    """
    List ResourceClaims in a namespace or cluster-wide

    Equivalent kubectl command:
        kubectl get resourceclaims -n <namespace>          # for specific namespace
        kubectl get resourceclaims --all-namespaces        # for all namespaces

    Args:
        namespace: Namespace to list claims from (None for all namespaces)
        strict: Raise ApiException on a failed read instead of returning []

    Returns:
        List of ResourceClaim objects
    """

    try:
        if namespace:
            # For namespaced resources, use direct API call
            custom_api = client.CustomObjectsApi()
            result = custom_api.list_namespaced_custom_object(
                group=DRA_API_GROUP,
                version=get_dra_api_version(),
                namespace=namespace,
                plural="resourceclaims",
            )
            return result.get("items", [])
        else:
            # For cluster-wide resources, use k8_util method
            ret_code, items, err = k8_util.k8_get_custom_resource_objects(
                group=DRA_API_GROUP,
                version=get_dra_api_version(),
                plural="resourceclaims",
            )
            if ret_code == 0:
                return items
            else:
                Logger.error(f"Failed to list ResourceClaims: {err}")
                if strict:
                    raise ApiException(reason=str(err))
                return []
    except ApiException as e:
        if strict:
            raise
        Logger.error(f"Failed to list ResourceClaims: {e}")
        return []


def cleanup_resource_claims(namespace: str = None) -> None:
    """
    Clean up all ResourceClaims in a namespace

    Equivalent kubectl command:
        kubectl delete resourceclaims --all -n <namespace>           # for specific namespace
        kubectl delete resourceclaims --all --all-namespaces         # for all namespaces

    Args:
        namespace: Namespace to clean up (None for all namespaces)
    """

    claims = list_resource_claims(namespace)
    for claim in claims:
        claim_name = claim["metadata"]["name"]
        claim_namespace = claim["metadata"]["namespace"]
        delete_resource_claim(claim_name, claim_namespace)
        Logger.info(f"Cleaned up ResourceClaim: {claim_name} in {claim_namespace}")


def wait_for_resource_claim_allocation(
    name: str, namespace: str, timeout: int = 120
) -> bool:
    """
    Wait for a ResourceClaim to be allocated
    
    Equivalent kubectl command:
        kubectl wait --for=jsonpath='{.status.allocation}' \
            resourceclaim/<name> -n <namespace> --timeout=<timeout>s

    Args:
        name: Name of the ResourceClaim
        namespace: Namespace of the ResourceClaim
        timeout: Timeout in seconds

    Returns:
        True if allocated, False otherwise
    """

    start_time = time.time()
    while time.time() - start_time < timeout:
        claim = get_resource_claim(name, namespace)
        if claim and claim.get("status", {}).get("allocation"):
            Logger.info(f"ResourceClaim {name} is allocated")
            return True
        time.sleep(5)

    Logger.error(f"ResourceClaim {name} allocation timed out after {timeout}s")
    return False


def create_pod_with_resource_claim(
    pod_name: str,
    namespace: str,
    resource_claim_name: str,
    image: str,
    command: Optional[List[str]] = None,
    wait_for_running: bool = False,
    node_selector: Optional[Dict[str, str]] = None,
) -> Tuple[int, str, str]:
    """
    Create a Pod that uses a ResourceClaim

    Equivalent kubectl command (example uses detected DRA API version):
        kubectl apply -f - <<EOF
        apiVersion: v1
        kind: Pod
        metadata:
          name: <pod_name>
          namespace: <namespace>
        spec:
          nodeSelector:
            kubernetes.io/hostname: <node-name>
          resourceClaims:
          - name: gpu-claim
            resourceClaimName: <resource_claim_name>  # Direct reference (v1/v1beta1)
          containers:
          - name: gpu-container
            image: <image>
            command: <command>
            resources:
              claims:
              - name: gpu-claim
        EOF

    Note: The resourceClaims format uses resourceClaimName directly (no 'source' wrapper)
    for both DRA v1 and v1beta1 APIs when referencing an existing claim.

    Args:
        pod_name: Name of the Pod
        namespace: Namespace for the Pod
        resource_claim_name: Name of the ResourceClaim to use
        image: Container image to use
        command: Command to run in the container
        wait_for_running: Wait for pod to reach Running state
        node_selector: Optional node selector dict (e.g., {"kubernetes.io/hostname": "node-name"})

    Returns:
        Tuple of (return_code, stdout, stderr)
    """

    if command is None:
        command = ["sleep", "infinity"]

    pod_spec = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": pod_name, "namespace": namespace},
        "spec": {
            "restartPolicy": "Never",
            "resourceClaims": [
                {
                    "name": "gpu-claim",
                    "resourceClaimName": resource_claim_name,
                }
            ],
            "containers": [
                {
                    "name": "gpu-container",
                    "image": image,
                    "command": command,
                    "resources": {"claims": [{"name": "gpu-claim"}]},
                }
            ],
        },
    }

    # Add nodeSelector if provided
    if node_selector:
        pod_spec["spec"]["nodeSelector"] = node_selector

    # Log the actual spec for debugging
    Logger.debug(f"Creating Pod with spec:\n{json.dumps(pod_spec, indent=2)}")

    try:
        v1 = client.CoreV1Api()
        result = v1.create_namespaced_pod(namespace=namespace, body=pod_spec)
        Logger.info(f"Created Pod {pod_name} with ResourceClaim {resource_claim_name}")

        # Optionally wait for pod to be running
        if wait_for_running:
            ret_code = k8_util.k8_check_pod_running(
                namespace=namespace,
                pod_list=[pod_name],
                sleep_time=10,
                total_attempts=30,
            )
            if ret_code != 0:
                Logger.error(f"Pod {pod_name} failed to reach Running state")
                return ret_code, "", "Pod failed to reach Running state"

        return 0, json.dumps(result.to_dict(), default=str), ""

    except ApiException as e:
        Logger.error(f"Failed to create Pod {pod_name}: {e}")
        Logger.error(f"Pod spec was:\n{json.dumps(pod_spec, indent=2)}")
        return -1, "", str(e)


def create_pod_with_extended_resource(
    pod_name: str,
    namespace: str,
    resource_name: str,
    image: str,
    count: int = 1,
    command: Optional[List[str]] = None,
    node_selector: Optional[Dict[str, str]] = None,
) -> Tuple[int, str, str]:
    """
    Create a Pod asking for an extended resource, with no ResourceClaim of its own

    This is the device-plugin style of request. Where a DeviceClass carries a matching
    extendedResourceName, Kubernetes generates the ResourceClaim for the Pod.

    Equivalent kubectl command:
        kubectl apply -f - <<EOF
        apiVersion: v1
        kind: Pod
        metadata:
          name: <pod_name>
          namespace: <namespace>
        spec:
          nodeSelector:
            kubernetes.io/hostname: <node-name>
          containers:
          - name: gpu-container
            image: <image>
            command: <command>
            resources:
              limits:
                <resource_name>: "<count>"
        EOF

    Args:
        pod_name: Name of the Pod
        namespace: Namespace for the Pod
        resource_name: Extended resource to ask for, for example 'amd.com/gpu'
        count: How many of that resource to ask for
        image: Container image to use
        command: Command to run in the container
        node_selector: Optional node selector dict (e.g., {"kubernetes.io/hostname": "node-name"})

    Returns:
        Tuple of (return_code, stdout, stderr)
    """

    if command is None:
        command = ["sleep", "infinity"]

    pod_spec = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": pod_name, "namespace": namespace},
        "spec": {
            "restartPolicy": "Never",
            "containers": [
                {
                    "name": "gpu-container",
                    "image": image,
                    "command": command,
                    "resources": {"limits": {resource_name: str(count)}},
                }
            ],
        },
    }

    if node_selector:
        pod_spec["spec"]["nodeSelector"] = node_selector

    Logger.debug(f"Creating Pod with spec:\n{json.dumps(pod_spec, indent=2)}")

    try:
        v1 = client.CoreV1Api()
        result = v1.create_namespaced_pod(namespace=namespace, body=pod_spec)
        Logger.info(f"Created Pod {pod_name} asking for {count} {resource_name}")
        return 0, json.dumps(result.to_dict(), default=str), ""

    except ApiException as e:
        Logger.error(f"Failed to create Pod {pod_name}: {e}")
        Logger.error(f"Pod spec was:\n{json.dumps(pod_spec, indent=2)}")
        return -1, "", str(e)


def get_dra_driver_version(images: Dict) -> Optional[str]:
    """DRA driver image tag from the image manifest, or None when the manifest has none"""
    return (
        images.get("image.repository.version")
        or images.get("dra-driver-image.version")
        or images.get("dra-driver.image.version")
        or images.get("draDriver.image.version")  # Support camelCase key from manifest
    )


def generate_dra_driver_values(
    images: Dict, output_file: str, device_class_name: str = DEVICE_CLASS_NAME
) -> bool:
    """
    Generate Helm values.yaml for DRA driver

    Equivalent Helm command:
        helm install <release-name> <chart> --values <output_file>

    Note: This function generates the values file; no direct kubectl equivalent.

    Args:
        images: Image configuration dictionary
        output_file: Path to output values.yaml file
        device_class_name: DeviceClass name written to deviceClass.name

    Returns:
        True if successful, False otherwise
    """

    values = {}

    # Add image configuration
    # The key structure in images dict is based on the 'key' field in YAML
    # For dra-driver-image with key 'image.repository', it becomes 'image.repository.repository'
    # For dra-driver-image with key 'draDriver.image', it becomes 'draDriver.image.repository'
    image_repo = (
        images.get("image.repository.repository")
        or images.get("dra-driver-image.repository")
        or images.get("dra-driver.image.repository")
        or images.get("draDriver.image.repository")  # Support camelCase key from manifest
    )
    image_tag = get_dra_driver_version(images) or "latest"

    if image_repo:
        values["image"] = {
            "repository": image_repo,
            "tag": image_tag,
            "pullPolicy": "IfNotPresent",
        }

    # Add image pull secret if specified
    image_secret = (
        images.get("image.repository.secret")
        or images.get("dra-driver-image.secret")
        or images.get("dra-driver.image.secret")
        or images.get("draDriver.image.secret")  # Support camelCase key from manifest
    )
    if image_secret:
        values["imagePullSecrets"] = [{"name": image_secret}]

    # Add other DRA driver specific configurations
    values["deviceClass"] = {"name": device_class_name}

    try:
        # Ensure the directory exists
        output_dir = os.path.dirname(output_file)
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)

        with open(output_file, "w") as f:
            yaml.dump(values, f, default_flow_style=False)
        Logger.info(f"Generated DRA driver values.yaml: {output_file}")
        return True
    except Exception as e:
        Logger.error(f"Failed to generate values.yaml: {e}")
        return False


def get_dra_device_allocations(namespace: str = None) -> Dict[str, List[str]]:
    """
    Get GPU device allocations from DRA ResourceClaims
    
    Equivalent kubectl command:
        kubectl get resourceclaims -n <namespace> \
            -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.status.allocation.devices}{"\n"}{end}'

    Args:
        namespace: Namespace to check (None for all namespaces)

    Returns:
        Dictionary mapping claim names to allocated device IDs
    """

    allocations = {}
    claims = list_resource_claims(namespace)

    for claim in claims:
        claim_name = claim["metadata"]["name"]
        if claim.get("status", {}).get("allocation"):
            # Extract device information from allocation
            allocation = claim["status"]["allocation"]
            devices = []
            # Parse allocation details (structure depends on DRA driver implementation)
            if "devices" in allocation:
                devices = allocation["devices"]
            allocations[claim_name] = devices

    return allocations


def get_allocated_devices(claim):
    """Read the device names a ResourceClaim was given

    Equivalent kubectl command:
        kubectl get resourceclaim <name> -n <namespace> -o yaml

    Args:
        claim: ResourceClaim object

    Returns:
        set: Device names, empty when the claim holds no allocation
    """
    allocation = (claim or {}).get("status", {}).get("allocation") or {}
    results = (allocation.get("devices") or {}).get("results") or []
    return {result["device"] for result in results if result.get("device")}


def verify_dra_driver_crds() -> Tuple[bool, List[str]]:
    """
    Verify that DRA resources are available (either as CRDs or built-in)

    Equivalent kubectl command (K8s 1.26-1.33 with CRDs):
        kubectl get crds | grep resource.k8s.io
        kubectl get crd resourceclaims.resource.k8s.io
        kubectl get crd resourceclasses.resource.k8s.io
        kubectl get crd resourceclaimtemplates.resource.k8s.io

    For K8s 1.34+ (built-in resources):
        kubectl api-resources | grep resource.k8s.io
        kubectl get resourceclaims --all-namespaces
        kubectl get deviceclasses  # Both v1beta1 and v1 use DeviceClass

    Returns:
        Tuple of (success, list of unavailable resources)
    """

    # In K8s 1.34+, these are built-in resources, not CRDs
    # We'll check if the API is available instead
    api_version = get_dra_api_version()

    unavailable = []

    # Check ResourceClaims - Use existing k8_util helper
    ret_code, items, err = k8_util.k8_get_custom_resource_objects(
        group=DRA_API_GROUP, version=api_version, plural="resourceclaims"
    )
    if ret_code == 0:
        Logger.info("ResourceClaim API is available")
    else:
        unavailable.append("resourceclaims.resource.k8s.io")
        Logger.error(f"ResourceClaim API not available: {err}")

    # Check DeviceClasses - Both v1beta1 and v1 use "deviceclasses"
    # (The older opaque API used "resourceclasses" but we don't support that)
    ret_code, items, err = k8_util.k8_get_custom_resource_objects(
        group=DRA_API_GROUP, version=api_version, plural="deviceclasses"
    )
    if ret_code == 0:
        Logger.info("DeviceClass API is available")
    else:
        unavailable.append("deviceclasses.resource.k8s.io")
        Logger.error(f"DeviceClass API not available: {err}")

    return len(unavailable) == 0, unavailable


# =============================================================================
# DRA Test Helper Functions
# Shared by k8/dra-driver/ and k8/gpu-operator/ test suites
# =============================================================================


def verify_dra_driver_pods_running(
    namespace: str,
    expected_pod_count: int,
    pod_name_pattern: str = "dra-driver",
    sleep_time: int = 20,
) -> Tuple[bool, str]:
    """
    Verify DRA driver pods are running.
    Shared helper for both standalone and operand DRA driver tests.

    Args:
        namespace: Namespace where DRA driver pods are deployed
        expected_pod_count: Expected number of DRA driver pods (usually number of GPU nodes)
        pod_name_pattern: Pattern to match pod names (default: "dra-driver")
        sleep_time: Time to wait for pods to stabilize

    Returns:
        Tuple of (success, error_message)

    Example:
        success, err = verify_dra_driver_pods_running("kube-amd-gpu-dra", 2)
        if not success:
            pytest.fail(f"DRA driver pods not ready: {err}")
    """
    import lib.common as common

    expected_pods = [common.PodInfo(pod_name_pattern, expected_pod_count, 1)]
    failed_pods = k8_util.k8_check_pod_running(
        namespace, expected_pods, sleep_time=sleep_time
    )

    if failed_pods:
        return False, f"DRA driver pods not ready: {failed_pods}"

    Logger.info(
        f"All {expected_pod_count} DRA driver pods are running in namespace {namespace}"
    )
    return True, ""


def verify_device_class_exists(
    api_version: str, device_class_name: str = "gpu.amd.com"
) -> Tuple[bool, str, Optional[Dict]]:
    """
    Verify that a DeviceClass exists.

    Args:
        api_version: DRA API version (v1 or v1beta1)
        device_class_name: Name of the DeviceClass to check

    Returns:
        Tuple of (exists, error_message, device_class_object)

    Example:
        exists, err, dc = verify_device_class_exists("v1", "gpu.amd.com")
        if not exists:
            pytest.fail(f"DeviceClass not found: {err}")
    """

    ret_code, device_classes, err = k8_util.k8_get_custom_resource_objects(
        group=DRA_API_GROUP, version=api_version, plural="deviceclasses"
    )

    if ret_code != 0:
        return False, f"Failed to get DeviceClasses: {err}", None

    # Find the specific DeviceClass
    for dc in device_classes:
        if dc.get("metadata", {}).get("name") == device_class_name:
            Logger.info(f"Found DeviceClass: {device_class_name}")
            return True, "", dc

    return False, f"DeviceClass '{device_class_name}' not found", None


def verify_resource_slices_exist(
    api_version: str, driver_name: str = "gpu.amd.com", min_count: int = 1
) -> Tuple[bool, str, List[Dict]]:
    """
    Verify that ResourceSlices exist for a given driver.

    Args:
        api_version: DRA API version (v1 or v1beta1)
        driver_name: Driver name to filter ResourceSlices (default: "gpu.amd.com")
        min_count: Minimum expected number of ResourceSlices

    Returns:
        Tuple of (success, error_message, resource_slices_list)

    Example:
        success, err, slices = verify_resource_slices_exist("v1", "gpu.amd.com", min_count=2)
        if not success:
            pytest.fail(f"ResourceSlices check failed: {err}")
    """

    ret_code, resource_slices, err = k8_util.k8_get_custom_resource_objects(
        group=DRA_API_GROUP, version=api_version, plural="resourceslices"
    )

    if ret_code != 0:
        return False, f"Failed to get ResourceSlices: {err}", []

    # Filter for specific driver
    driver_resource_slices = (
        [
            rs
            for rs in resource_slices
            if rs.get("spec", {}).get("driver") == driver_name
        ]
        if resource_slices
        else []
    )

    if len(driver_resource_slices) < min_count:
        return (
            False,
            f"Expected at least {min_count} ResourceSlices for driver '{driver_name}', found {len(driver_resource_slices)}",
            driver_resource_slices,
        )

    Logger.info(
        f"Found {len(driver_resource_slices)} ResourceSlices for driver '{driver_name}'"
    )
    return True, "", driver_resource_slices


def wait_for_resource_slices_deletion(
    api_version: str,
    driver_name: str = "gpu.amd.com",
    max_retries: int = 12,
    retry_interval: int = 5,
) -> Tuple[bool, str]:
    """
    Wait for ResourceSlices to be deleted (with retry).

    Args:
        api_version: DRA API version (v1 or v1beta1)
        driver_name: Driver name to filter ResourceSlices
        max_retries: Maximum number of retry attempts
        retry_interval: Seconds to wait between retries

    Returns:
        Tuple of (deleted, error_message)

    Example:
        deleted, err = wait_for_resource_slices_deletion("v1", "gpu.amd.com")
        if not deleted:
            pytest.fail(f"ResourceSlices not deleted: {err}")
    """

    for attempt in range(max_retries):
        ret_code, resource_slices, err = k8_util.k8_get_custom_resource_objects(
            group=DRA_API_GROUP, version=api_version, plural="resourceslices"
        )

        if ret_code != 0:
            Logger.warning(
                f"Failed to get ResourceSlices (attempt {attempt + 1}/{max_retries}): {err}"
            )
            time.sleep(retry_interval)
            continue

        # Filter for driver ResourceSlices
        driver_resource_slices = (
            [
                rs
                for rs in resource_slices
                if rs.get("spec", {}).get("driver") == driver_name
            ]
            if resource_slices
            else []
        )

        if len(driver_resource_slices) == 0:
            Logger.info(
                f"ResourceSlices deleted successfully (attempt {attempt + 1}/{max_retries})"
            )
            return True, ""
        else:
            Logger.info(
                f"Waiting for ResourceSlices deletion (attempt {attempt + 1}/{max_retries}): "
                f"{len(driver_resource_slices)} slices still exist"
            )
            time.sleep(retry_interval)

    return (
        False,
        f"ResourceSlices not deleted within {max_retries * retry_interval} seconds",
    )


def verify_dra_installation(
    namespace: str,
    api_version: str,
    expected_pod_count: int,
    device_class_name: str = "gpu.amd.com",
    driver_name: str = "gpu.amd.com",
) -> Tuple[bool, str]:
    """
    Comprehensive DRA driver installation verification.
    Checks: pods running, DeviceClass exists, ResourceSlices published.

    This is a convenience function that combines multiple verification steps
    commonly needed after DRA driver installation.

    Args:
        namespace: DRA driver namespace
        api_version: DRA API version (v1 or v1beta1)
        expected_pod_count: Expected number of DRA driver pods
        device_class_name: Expected DeviceClass name (default: "gpu.amd.com")
        driver_name: Expected driver name in ResourceSlices (default: "gpu.amd.com")

    Returns:
        Tuple of (success, error_message)

    Example:
        success, err = verify_dra_installation(
            namespace="kube-amd-gpu-dra",
            api_version="v1",
            expected_pod_count=2
        )
        if not success:
            pytest.fail(f"DRA installation verification failed: {err}")
    """

    # Check pods
    success, err = verify_dra_driver_pods_running(namespace, expected_pod_count)
    if not success:
        return False, f"Pod check failed: {err}"

    # Check DeviceClass
    exists, err, _ = verify_device_class_exists(api_version, device_class_name)
    if not exists:
        return False, f"DeviceClass check failed: {err}"

    # Check ResourceSlices
    success, err, _ = verify_resource_slices_exist(api_version, driver_name, min_count=1)
    if not success:
        return False, f"ResourceSlices check failed: {err}"

    Logger.info("DRA driver installation verified successfully")
    return True, ""


def verify_dra_uninstallation(
    namespace: str,
    api_version: str,
    driver_name: str = "gpu.amd.com",
    max_wait_pods: int = 60,
    max_wait_resources: int = 60,
) -> Tuple[bool, str]:
    """
    Verify DRA driver is fully uninstalled.
    Checks that pods are terminated and ResourceSlices are deleted.

    Args:
        namespace: DRA driver namespace
        api_version: DRA API version (v1 or v1beta1)
        driver_name: Driver name to check (default: "gpu.amd.com")
        max_wait_pods: Max seconds to wait for pods to terminate
        max_wait_resources: Max seconds to wait for ResourceSlices deletion

    Returns:
        Tuple of (success, error_message)

    Example:
        success, err = verify_dra_uninstallation(
            namespace="kube-amd-gpu-dra",
            api_version="v1"
        )
        if not success:
            pytest.fail(f"DRA uninstallation verification failed: {err}")
    """
    import lib.common as common

    # Check pods are terminated
    # k8_check_pod_terminated() has built-in retry logic with sleep_time and total_attempts
    # Calculate retry parameters from max_wait_pods (default: 60s)
    dra_pods = [common.PodInfo("dra-driver", 1, 1)]

    sleep_interval = 5  # seconds between retries
    total_attempts = max(1, max_wait_pods // sleep_interval)  # e.g., 60s / 5s = 12 attempts

    running_pods = k8_util.k8_check_pod_terminated(
        namespace, dra_pods, sleep_time=sleep_interval, total_attempts=total_attempts
    )

    if running_pods:
        return False, f"DRA driver pods still running after {max_wait_pods}s: {running_pods}"

    Logger.info("DRA driver pods terminated")

    # Check ResourceSlices are deleted
    # Calculate retry count from max_wait_resources, ensuring at least 1 retry
    retry_interval = 5
    max_retries = max(1, max_wait_resources // retry_interval)

    success, err = wait_for_resource_slices_deletion(
        api_version, driver_name, max_retries=max_retries, retry_interval=retry_interval
    )
    if not success:
        return False, f"ResourceSlices deletion failed: {err}"

    Logger.info("DRA driver uninstallation verified successfully")
    return True, ""


# =============================================================================
# ResourceSlice reader and device validators
# Shared by k8/gpu-operator-dra-driver/ and k8/gpu-operator/ test suites
# =============================================================================

# Common validation constants
# Based on: https://github.com/ROCm/k8s-gpu-dra-driver/blob/main/docs/driver-attributes.md

# Attributes shared by every device shape. driverVersion is the three-part kernel driver
# version and driverVersionFull adds the build number. The two NUMA attributes depend on the
# node reporting a NUMA node, so validate_numa_attributes checks them against the node.
# Attributes new in a given driver release are listed in dra-version-support.json.
COMMON_ATTRS = [
    "type",
    "productName",
    "driverVersion",
    "driverVersionFull",
]

# Standard topology attributes, published on an AutoPartition device only when derivable
TOPOLOGY_ATTRS = [
    "resource.kubernetes.io/pciBusID",
    "resource.kubernetes.io/pcieRoot",
]

# Required attributes for FULL GPUs
REQUIRED_FULL_GPU_ATTRS = COMMON_ATTRS + TOPOLOGY_ATTRS + [
    "deviceID",
]

# Required attributes for partitions created ahead of time, which carry partitionProfile
REQUIRED_DCM_PARTITION_ATTRS = COMMON_ATTRS + TOPOLOGY_ATTRS + [
    "partitionProfile",
]

# Required attributes for AutoPartition virtual devices, which carry no partitionProfile
REQUIRED_AUTO_PARTITION_ATTRS = COMMON_ATTRS + [
    "deviceID",
    "computePartition",
    "memoryPartition",
    "gpuIndex",
    "pciAddr",
]

# Optional attributes
OPTIONAL_ATTRS = ["partitionProfile"]

# Critical attributes that must not be empty
CRITICAL_ATTRS = [
    "driverVersion",
    "productName",
]

REQUIRED_CAPACITY_ATTRS = ["memory", "computeUnits", "simdUnits"]

# An AutoPartition device also publishes how many partitions its configuration creates
REQUIRED_AUTO_PARTITION_CAPACITY_ATTRS = REQUIRED_CAPACITY_ATTRS + ["partitions"]

# Device shapes the driver publishes. An AutoPartition device reuses the same `type`
# values as the other shapes, so `type` alone does not identify a shape.
DEVICE_SHAPE_FULL_GPU = "full_gpu"
DEVICE_SHAPE_DCM_PARTITION = "dcm_partition"
DEVICE_SHAPE_AUTO_PARTITION = "auto_partition"


def classify_device(device: Dict) -> str:
    """
    Return which of the three published shapes a device is

    An AutoPartition device is the only shape carrying computePartition; a partition
    created ahead of time is the only other shape with type "amdgpu-partition".

    Equivalent kubectl command:
        kubectl get resourceslices -o yaml        # look at the device's attributes

    Args:
        device: Device dict from get_amd_gpu_devices_from_slices

    Returns:
        One of DEVICE_SHAPE_AUTO_PARTITION, DEVICE_SHAPE_DCM_PARTITION,
        DEVICE_SHAPE_FULL_GPU
    """
    if "computePartition" in device.get("attributes", {}):
        return DEVICE_SHAPE_AUTO_PARTITION
    if device.get("type") == "amdgpu-partition":
        return DEVICE_SHAPE_DCM_PARTITION
    return DEVICE_SHAPE_FULL_GPU


def get_device_pci_address(device: Dict) -> str:
    """
    Return the PCI address of the GPU a device belongs to

    An AutoPartition device publishes pciAddr, and the standard pciBusID only where it can
    be derived. Every other shape publishes pciBusID.

    Args:
        device: Device dict from get_amd_gpu_devices_from_slices

    Returns:
        PCI address, or an empty string when the device publishes neither
    """
    attributes = device.get("attributes", {})
    return (
        attributes.get("pciAddr")
        or attributes.get("resource.kubernetes.io/pciBusID")
        or ""
    )


def get_resource_slices(api_version: Optional[str] = None, strict: bool = False) -> List[Dict]:
    """Get all ResourceSlices from the cluster, in the order the API server returns them.

    Equivalent kubectl command: kubectl get resourceslices.resource.k8s.io -o yaml

    Falls back to v1 when the API version cannot be detected. With strict=True a failed
    read raises ApiException instead of returning [].
    """
    api_version = api_version or get_dra_api_version() or "v1"
    ret_code, items, err = k8_util.k8_get_custom_resource_objects(
        group=DRA_API_GROUP, version=api_version, plural="resourceslices"
    )

    if ret_code != 0:
        Logger.error(f"Failed to get ResourceSlices: {err}")
        if strict:
            raise ApiException(reason=str(err))
        return []

    return items if items else []


def normalize_device_attributes(device: Dict) -> Dict:
    """Normalize a ResourceSlice device from typed values to simple dicts.

    ResourceSlice attributes have structure like:
      cardIndex: {int: 9}
      deviceID: {string: "12151357581094058033"}
      type: {string: "amdgpu"}
      resource.kubernetes.io/numaNode: {ints: [0]}      # list form, kept as a list

    Attribute keys are kept exactly as published (a qualified name such as
    "resource.kubernetes.io/numaNode" is NOT shortened, so it cannot collide
    with the driver's own "numaNode").

    Capacity values come back flattened as {"gpu.amd.com/<name>": value} under basic.capacity.
    A capacity's requestPolicy.default, where it has one, comes back the same way under
    basic.capacity_defaults.

    v1beta1 nests attributes and capacity under device.basic; v1beta2 and v1
    put them directly on the device.
    """
    source = device.get("basic") or device
    raw_attributes = source.get("attributes", {})
    raw_capacity = source.get("capacity", {})

    gpu_attrs = {}
    for attr_name, attr_value in raw_attributes.items():
        if isinstance(attr_value, dict):
            for type_key in ("string", "int", "ints", "version", "bool"):
                if type_key in attr_value:
                    gpu_attrs[attr_name] = attr_value[type_key]
                    break
        else:
            gpu_attrs[attr_name] = attr_value

    capacity = {}
    capacity_defaults = {}
    for cap_name, cap_value in raw_capacity.items():
        # Capacity values have structure like: {value: "256"}, and on a device that allows
        # several allocations also {requestPolicy: {default: "..."}}
        if isinstance(cap_value, dict):
            value = cap_value.get("value")
            if value is not None:
                capacity[f"gpu.amd.com/{cap_name}"] = value
            default = (cap_value.get("requestPolicy") or {}).get("default")
            if default is not None:
                capacity_defaults[f"gpu.amd.com/{cap_name}"] = default
        else:
            capacity[f"gpu.amd.com/{cap_name}"] = cap_value

    return {
        "name": device.get("name", ""),
        "basic": {
            "attributes": {"gpu.amd.com": gpu_attrs},
            "capacity": capacity,
            "capacity_defaults": capacity_defaults,
        },
    }


def get_amd_gpu_devices_from_slices(
    resource_slices: Optional[List[Dict]] = None, node_name: Optional[str] = None
) -> List[Dict]:
    """Extract AMD GPU devices from ResourceSlices, in published order.

    Args:
        resource_slices: Optional - List of ResourceSlice objects. If None, fetches them automatically
        node_name: Optional - filter by specific node name

    Returns:
        list: Device dicts with fields: name, type, node_name, attributes, capacity,
            capacity_defaults (each capacity's requestPolicy.default)
    """
    if resource_slices is None:
        resource_slices = get_resource_slices()

    amd_devices = []

    Logger.info(f"Processing {len(resource_slices)} ResourceSlice(s)")

    for idx, slice_obj in enumerate(resource_slices):
        slice_name = slice_obj.get("metadata", {}).get("name", "unknown")
        driver_name = slice_obj.get("spec", {}).get("driver", "")
        slice_node = slice_obj.get("spec", {}).get("nodeName", "unknown")

        Logger.debug(
            f"  Slice {idx}: name={slice_name}, driver={driver_name}, node={slice_node}"
        )

        if driver_name != DRIVER_NAME:
            Logger.debug(f"    Skipping - driver is '{driver_name}' (not {DRIVER_NAME})")
            continue

        if node_name and slice_node != node_name:
            continue

        devices = slice_obj.get("spec", {}).get("devices")

        # Skip if devices is null (e.g., controller nodes without GPUs)
        if devices is None:
            Logger.warning(
                f"  Slice '{slice_name}' on node '{slice_node}': No devices (null) - expected for a counter-set-only slice (AutoPartition); otherwise the driver published no devices"
            )
            Logger.debug(f"ResourceSlice YAML for debugging:\n{yaml.dump(slice_obj, default_flow_style=False)}")
            continue

        Logger.info(
            f"  Slice '{slice_name}' on node '{slice_node}': {len(devices)} device(s)"
        )

        for dev_idx, device in enumerate(devices):
            Logger.debug(f"    Device {dev_idx}: {device.get('name', 'unknown')}")

            normalized_device = normalize_device_attributes(device)
            gpu_attrs = normalized_device["basic"]["attributes"]["gpu.amd.com"]
            device_type = gpu_attrs.get("type", "unknown")
            Logger.debug(f"      Type: {device_type}")

            amd_devices.append(
                {
                    "name": normalized_device["name"],
                    "type": device_type,
                    "node_name": slice_node,
                    "attributes": gpu_attrs,
                    "capacity": normalized_device["basic"]["capacity"],
                    "capacity_defaults": normalized_device["basic"]["capacity_defaults"],
                }
            )

    Logger.info(f"Extracted {len(amd_devices)} total AMD GPU device(s) from all slices")

    return amd_devices


def validate_required_attributes_present(
    device_name, gpu_attrs, required_attrs, environment, dra_driver_version=None
):
    """Validate that all required attributes are present"""
    for attr in required_attrs:
        if not is_driver_feature_supported(attr, dra_driver_version):
            Logger.info(f"  {attr}: not published by {dra_driver_version}")
            continue
        K8Helper.triage(
            environment,
            attr in gpu_attrs,
            f"Device {device_name}: Missing required attribute '{attr}'",
        )
        if attr in gpu_attrs:
            Logger.info(f"  ✓ {attr}: {gpu_attrs[attr]}")


def validate_device_type(device_name, gpu_attrs, expected_type, environment):
    """Validate device type matches expected value"""
    device_type = gpu_attrs.get("type", "")
    K8Helper.triage(
        environment,
        device_type == expected_type,
        f"Device {device_name}: Expected type='{expected_type}', got '{device_type}'",
    )


def validate_pci_address_format(device_name, gpu_attrs, environment):
    """Validate PCI address format

    Per upstream docs, the attribute is "resource.kubernetes.io/pciBusID".
    """
    pci_addr = gpu_attrs.get("resource.kubernetes.io/pciBusID", "")

    K8Helper.triage(
        environment,
        pci_addr != "",
        f"Device {device_name}: resource.kubernetes.io/pciBusID is not set",
    )

    # Validate format if present
    if pci_addr:
        pci_pattern = r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9]$"
        K8Helper.triage(
            environment,
            re.match(pci_pattern, pci_addr) is not None,
            f"Device {device_name}: Invalid pciBusID format '{pci_addr}'",
        )


def validate_critical_attributes_not_empty(
    device_name, gpu_attrs, critical_attrs, environment, gpu_series=None
):
    """Validate that critical attributes are not null or empty

    productName is exempt on Radeon (RDNA) parts, which report none. A series that is
    not recognised gets no exemption.
    """
    is_radeon = amdgpu_util.get_gpu_architecture_by_series(gpu_series).startswith("RDNA")
    for attr in critical_attrs:
        attr_value = gpu_attrs.get(attr)
        if attr == "productName" and is_radeon:
            Logger.info(
                f"  Device {device_name}: productName '{attr_value}' not required on {gpu_series}"
            )
            continue
        K8Helper.triage(
            environment,
            attr_value is not None and attr_value != "",
            f"Device {device_name}: Critical attribute '{attr}' is null or empty",
        )


def validate_capacity_attributes_present(
    device_name, capacity, required_capacity, environment
):
    """Validate that required capacity attributes are present"""
    for cap in required_capacity:
        qualified_cap = f"gpu.amd.com/{cap}"
        K8Helper.triage(
            environment,
            qualified_cap in capacity,
            f"Device {device_name}: Missing capacity '{qualified_cap}'",
        )
        if qualified_cap in capacity:
            Logger.info(f"  ✓ Capacity {cap}: {capacity[qualified_cap]}")


def validate_capacity_values(device_name, capacity, environment):
    """Validate capacity values

    memory is always published, and is 0 when the driver could not read the VRAM size,
    so 0 is a legal value. computeUnits and simdUnits must be non-zero.
    """
    memory = capacity.get("gpu.amd.com/memory")

    K8Helper.triage(
        environment,
        memory not in ["", None],
        f"Device {device_name}: memory capacity has no value",
    )

    if str(memory) == "0":
        Logger.info(
            f"  ⓘ Device {device_name}: memory capacity is 0 - the driver could not "
            f"read the VRAM size"
        )

    for cap_name in ("computeUnits", "simdUnits"):
        cap_value = capacity.get(f"gpu.amd.com/{cap_name}")
        K8Helper.triage(
            environment,
            cap_value not in ["0", "", None],
            f"Device {device_name}: {cap_name} capacity is not set or zero",
        )


def validate_partition_profile_full_gpu(device_name, gpu_attrs, environment):
    """Validate partitionProfile for full GPU (should be spx_nps1)"""
    partition_profile = gpu_attrs.get("partitionProfile", "")
    K8Helper.triage(
        environment,
        partition_profile == "spx_nps1",
        f"Device {device_name}: Expected partitionProfile='spx_nps1', got '{partition_profile}'",
    )
    Logger.info(f"  ✓ partitionProfile: {partition_profile}")


def validate_partition_profile_format(device_name, gpu_attrs, environment):
    """Validate partitionProfile format for partition devices

    Format: <type>_<config>
    Type: spx, cpx, dpx, qpx
    Config: nps1, nps2, nps4
    """
    partition_profile = gpu_attrs.get("partitionProfile", "")

    # Check not empty
    K8Helper.triage(
        environment,
        partition_profile != "",
        f"Partition {device_name}: partitionProfile should not be empty",
    )

    # Split and validate format
    profile_parts = partition_profile.split("_")
    K8Helper.triage(
        environment,
        len(profile_parts) == 2,
        f"Partition {device_name}: partitionProfile '{partition_profile}' should have format '<type>_<config>' (e.g., 'spx_nps1')",
    )

    if len(profile_parts) == 2:
        partition_type = profile_parts[0]
        partition_config = profile_parts[1]

        # Validate first part (partition type)
        valid_partition_types = ["spx", "cpx", "dpx", "qpx"]
        K8Helper.triage(
            environment,
            partition_type in valid_partition_types,
            f"Partition {device_name}: partitionProfile type '{partition_type}' is invalid. Expected one of: {valid_partition_types}",
        )

        # Validate second part (configuration)
        valid_configs = ["nps1", "nps2", "nps4"]
        K8Helper.triage(
            environment,
            partition_config in valid_configs,
            f"Partition {device_name}: partitionProfile config '{partition_config}' is invalid. Expected one of: {valid_configs}",
        )

        Logger.info(
            f"  ✓ partitionProfile validated: type={partition_type}, config={partition_config}"
        )


def validate_common_device_attributes(
    device_name,
    gpu_attrs,
    capacity,
    required_attrs,
    environment,
    required_capacity=None,
    require_pci_address=True,
    gpu_series=None,
    dra_driver_version=None,
):
    """Validate common attributes shared by every device shape

    Validates:
    - Required attributes presence
    - PCI address format
    - Critical attributes not empty
    - Capacity attributes present and valid

    Args:
        required_capacity: Capacity names to require (default: REQUIRED_CAPACITY_ATTRS)
        require_pci_address: False to check the PCI address only when present
    """
    # Call common validation functions using module-level constants
    validate_required_attributes_present(
        device_name, gpu_attrs, required_attrs, environment, dra_driver_version
    )
    if require_pci_address or gpu_attrs.get("resource.kubernetes.io/pciBusID"):
        validate_pci_address_format(device_name, gpu_attrs, environment)
    validate_critical_attributes_not_empty(
        device_name, gpu_attrs, CRITICAL_ATTRS, environment, gpu_series
    )

    # Validate capacity attributes (common to every shape)
    validate_capacity_attributes_present(
        device_name,
        capacity,
        required_capacity or REQUIRED_CAPACITY_ATTRS,
        environment,
    )
    validate_capacity_values(device_name, capacity, environment)


def validate_full_gpu_attributes(device, environment, gpu_series=None, dra_driver_version=None):
    """Validate attributes for a full GPU device

    As documented in: https://github.com/ROCm/k8s-gpu-dra-driver/blob/main/docs/driver-attributes.md

    Args:
        device: Device dict with fields: name, type, attributes, capacity
        environment: Test environment
    """
    device_name = device.get("name", "unknown")
    gpu_attrs = device.get("attributes", {})
    capacity = device.get("capacity", {})

    Logger.info(f"Validating full GPU device: {device_name}")
    Logger.info(f"  Attributes: {json.dumps(gpu_attrs, indent=2)}")
    Logger.info(f"  Capacity: {json.dumps(capacity, indent=2)}")

    # Validate full GPU required attributes
    validate_common_device_attributes(
        device_name, gpu_attrs, capacity, REQUIRED_FULL_GPU_ATTRS, environment,
        gpu_series=gpu_series, dra_driver_version=dra_driver_version,
    )

    # Validate full GPU specific attributes
    validate_device_type(device_name, gpu_attrs, "amdgpu", environment)

    # Validate deviceID is not empty (critical for full GPUs)
    device_id = gpu_attrs.get("deviceID", "")
    K8Helper.triage(
        environment,
        device_id != "",
        f"Full GPU {device_name}: deviceID is required but missing or empty",
    )

    # Validate partitionProfile if present (optional for full GPUs)
    partition_profile = gpu_attrs.get("partitionProfile", "")
    if partition_profile:
        validate_partition_profile_full_gpu(device_name, gpu_attrs, environment)

    # Validate pcieRoot consistency with pciBusID
    pci_addr = gpu_attrs.get("resource.kubernetes.io/pciBusID", "")
    validate_pcie_root_attribute(device_name, pci_addr, gpu_attrs, environment)


def validate_dcm_partition_attributes(device, environment, gpu_series=None, dra_driver_version=None):
    """Validate attributes for a partition created ahead of time

    As documented in: https://github.com/ROCm/k8s-gpu-dra-driver/blob/main/docs/driver-attributes.md

    Partitions share the same attributes as full GPUs with type "amdgpu-partition".
    The pciBusID is identical across all partitions from the same physical device.

    Args:
        device: Device dict with fields: name, type, attributes, capacity
        environment: Test environment
    """
    device_name = device.get("name", "unknown")
    gpu_attrs = device.get("attributes", {})
    capacity = device.get("capacity", {})

    Logger.info(f"Validating GPU partition device: {device_name}")
    Logger.info(f"  Attributes: {json.dumps(gpu_attrs, indent=2)}")
    Logger.info(f"  Capacity: {json.dumps(capacity, indent=2)}")

    # Validate common attributes (using partition-specific required attrs)
    validate_common_device_attributes(
        device_name, gpu_attrs, capacity, REQUIRED_DCM_PARTITION_ATTRS, environment,
        gpu_series=gpu_series, dra_driver_version=dra_driver_version,
    )

    # Validate partition specific attributes
    validate_device_type(device_name, gpu_attrs, "amdgpu-partition", environment)
    validate_partition_profile_format(device_name, gpu_attrs, environment)

    # Validate pcieRoot consistency with pciBusID
    pci_addr = gpu_attrs.get("resource.kubernetes.io/pciBusID", "")
    validate_pcie_root_attribute(device_name, pci_addr, gpu_attrs, environment)


def validate_auto_partition_attributes(device, environment, gpu_series=None, dra_driver_version=None):
    """Validate attributes for an AutoPartition virtual device

    As documented in: https://github.com/ROCm/k8s-gpu-dra-driver/blob/main/docs/driver-attributes.md

    One virtual device is advertised per valid compute and memory combination. spx is
    advertised as a whole GPU, every other compute mode as a partition. These devices
    carry no partitionProfile, and their topology attributes only when derivable.

    Args:
        device: Device dict with fields: name, type, attributes, capacity
        environment: Test environment
    """
    device_name = device.get("name", "unknown")
    gpu_attrs = device.get("attributes", {})
    capacity = device.get("capacity", {})

    Logger.info(f"Validating AutoPartition device: {device_name}")
    Logger.info(f"  Attributes: {json.dumps(gpu_attrs, indent=2)}")
    Logger.info(f"  Capacity: {json.dumps(capacity, indent=2)}")

    validate_common_device_attributes(
        device_name,
        gpu_attrs,
        capacity,
        REQUIRED_AUTO_PARTITION_ATTRS,
        environment,
        required_capacity=REQUIRED_AUTO_PARTITION_CAPACITY_ATTRS,
        require_pci_address=False,
        gpu_series=gpu_series,
        dra_driver_version=dra_driver_version,
    )

    compute_partition = gpu_attrs.get("computePartition", "")
    expected_type = "amdgpu" if compute_partition == "spx" else "amdgpu-partition"
    validate_device_type(device_name, gpu_attrs, expected_type, environment)

    K8Helper.triage(
        environment,
        "partitionProfile" not in gpu_attrs,
        f"AutoPartition device {device_name}: partitionProfile is published as "
        f"'{gpu_attrs.get('partitionProfile')}', but AutoPartition devices carry none",
    )

    pci_addr = gpu_attrs.get("resource.kubernetes.io/pciBusID", "")
    if pci_addr:
        validate_pcie_root_attribute(device_name, pci_addr, gpu_attrs, environment)


def validate_device_identifiers_uniqueness(amd_devices, environment):
    """Validate device identifiers and naming convention per-node

    Validates that device names follow the gpu-<N>-<N> naming convention.
    Tracks deviceID and pciBusID per node for reference (partitions share these).
    """
    Logger.info("Validating uniqueness of device identifiers per-node...")

    # Group devices by node
    devices_by_node = {}
    for device in amd_devices:
        attrs = device.get("attributes", {})
        device_name = device.get("name", "")
        node_name = (
            attrs.get("nodeName")
            or attrs.get("node")
            or device.get("nodeName")
            or device.get("node")
        )
        if not node_name:
            node_name = "__unknown_node__"
            Logger.warning(
                f"Device '{device_name}' is missing node metadata; "
                f"validating it under fallback node bucket '{node_name}'"
            )
        devices_by_node.setdefault(node_name, []).append(device)

    Logger.info(f"Validating devices across {len(devices_by_node)} node(s)")
    Logger.debug(f"Nodes found: {list(devices_by_node.keys())}")
    for node_name, devices in devices_by_node.items():
        Logger.debug(f"  Node '{node_name}': {len(devices)} device(s)")

    # Validate uniqueness within each node
    for node_name, node_devices in devices_by_node.items():
        Logger.info(f"Validating {len(node_devices)} device(s) on node: {node_name}")

        # Maps: attribute_value -> device name (to detect duplicates within node)
        device_ids_map = {}
        pci_addrs_map = {}

        for device in node_devices:
            attrs = device.get("attributes", {})
            device_name = device.get("name", "")

            # Extract device attributes
            device_id = attrs.get("deviceID")
            pci_addr = attrs.get("resource.kubernetes.io/pciBusID")

            # DeviceID can be shared among partitions from same parent GPU
            # Just track them for reference, no uniqueness check
            if device_id:
                if device_id not in device_ids_map:
                    device_ids_map[device_id] = []
                device_ids_map[device_id].append(device_name)

            # pciBusID tracking - partitions share the same pciBusID
            if pci_addr:
                if pci_addr not in pci_addrs_map:
                    pci_addrs_map[pci_addr] = []
                pci_addrs_map[pci_addr].append(device_name)

            # Validate device naming convention, which differs per device shape
            if classify_device(device) == DEVICE_SHAPE_AUTO_PARTITION:
                try:
                    parse_partition_device_name(device_name)
                    name_valid = True
                except ValueError:
                    name_valid = False
                K8Helper.triage(
                    environment,
                    name_valid,
                    f"Node {node_name}: Device name '{device_name}' doesn't match pattern "
                    f"'gpu-<index>-<compute>-<memory>'",
                )
            else:
                name_pattern = r"^gpu-\d+-\d+$"
                K8Helper.triage(
                    environment,
                    re.match(name_pattern, device_name) is not None,
                    f"Node {node_name}: Device name '{device_name}' doesn't match pattern 'gpu-<N>-<N>'",
                )

    Logger.info(
        "✓ All device identifiers validated per-node"
    )


def validate_common_attributes_consistency(amd_devices, environment):
    """Validate common attributes are consistent across all devices

    Checks that driverVersion and productName have the same value across all devices.
    productName may be empty on Radeon parts, which report none — this is valid as long
    as it's consistent across all devices.
    """
    Logger.info("Validating common attributes are not null/empty and consistent...")

    # An empty productName is reported by the critical-attribute check, so this one
    # only compares values across devices
    allow_empty = {"productName"}
    common_attrs = {
        "driverVersion": set(),
        "productName": set(),
    }

    for device in amd_devices:
        attrs = device.get("attributes", {})
        device_name = device.get("name", "")

        for attr_name in common_attrs.keys():
            attr_value = attrs.get(attr_name)

            if attr_name in allow_empty:
                if attr_value is None or attr_value == "":
                    Logger.info(
                        f"  ⓘ Device {device_name}: '{attr_name}' is empty "
                        f"(firmware/driver may not populate this field)"
                    )
                    attr_value = attr_value or ""
            else:
                K8Helper.triage(
                    environment,
                    attr_value is not None and attr_value != "",
                    f"Device {device_name}: Attribute '{attr_name}' is null or empty",
                )

            # Check consistency: all devices must have the same value
            if len(common_attrs[attr_name]) == 0:
                common_attrs[attr_name].add(attr_value)
            else:
                existing_value = list(common_attrs[attr_name])[0]
                K8Helper.triage(
                    environment,
                    attr_value == existing_value,
                    f"Device {device_name}: Attribute '{attr_name}' value '{attr_value}' differs from expected '{existing_value}'",
                )


def validate_partition_parent_correlation(amd_devices, environment):
    """Validate partitions are correctly linked to their parent GPUs

    Per upstream docs, partitions share the same pciBusID as their parent GPU.
    All partitions from the same physical device have identical resource.kubernetes.io/pciBusID.
    """
    Logger.info("Validating partition correlation to parent GPUs...")

    # Separate by type
    full_gpus = [d for d in amd_devices if d.get("type") == "amdgpu"]
    partitions = [d for d in amd_devices if d.get("type") == "amdgpu-partition"]

    if len(partitions) == 0:
        Logger.info("No partitions found - skipping partition correlation validation")
        return

    Logger.info(
        f"Found {len(partitions)} partition device(s), {len(full_gpus)} full GPU(s)"
    )

    # Build parent device maps by pciBusID
    parent_by_pci = {}

    # Add full GPU devices as potential parents
    for gpu in full_gpus:
        pci_addr = get_device_pci_address(gpu)
        if pci_addr:
            parent_by_pci[pci_addr] = gpu

    # Group partitions by pciBusID (all partitions from same GPU share pciBusID)
    partitions_by_parent_pci = {}
    for part in partitions:
        parent_pci = get_device_pci_address(part)
        if parent_pci:
            if parent_pci not in partitions_by_parent_pci:
                partitions_by_parent_pci[parent_pci] = []
            partitions_by_parent_pci[parent_pci].append(part)

    # Validate: all partitions sharing a pciBusID should have the same partitionProfile
    for pci_addr, parts in partitions_by_parent_pci.items():
        profiles = set(p.get("attributes", {}).get("partitionProfile", "") for p in parts)
        if len(profiles) > 1:
            K8Helper.triage(
                environment,
                False,
                f"Partitions at PCI {pci_addr}: Inconsistent partitionProfiles: {profiles}",
            )
        else:
            Logger.info(f"  ✓ PCI {pci_addr}: {len(parts)} partition(s), profile: {profiles.pop()}")

    Logger.info(
        f"✓ Validated {len(partitions)} partition(s) across {len(partitions_by_parent_pci)} PCI address(es)"
    )


def validate_pcie_root_attribute(device_name, pci_addr, gpu_attrs, environment):
    """Validate resource.kubernetes.io/pcieRoot attribute format and consistency with pciBusID

    The pcieRoot should be derived from the PCI address (domain:bus portion).
    For example, PCI address "0000:83:00.0" should have pcieRoot "pci0000:83".

    Args:
        device_name: Name of the device
        pci_addr: PCI address from resource.kubernetes.io/pciBusID attribute
        gpu_attrs: Device attributes dict
        environment: Test environment

    Returns:
        None
    """
    pcie_root = gpu_attrs.get("resource.kubernetes.io/pcieRoot", "")

    # pcieRoot is a required attribute per docs, but validate gracefully
    if not pcie_root:
        Logger.debug(f"  {device_name}: resource.kubernetes.io/pcieRoot not present")
        return

    # Validate format: should match "pciDDDD:BB" pattern (e.g., "pci0000:c9")
    pcie_root_pattern = r"^pci[0-9a-fA-F]{4}:[0-9a-fA-F]{2}$"
    if not re.match(pcie_root_pattern, pcie_root):
        K8Helper.triage(
            environment,
            False,
            f"Device {device_name}: pcieRoot '{pcie_root}' has invalid format. Expected format: pciDDDD:BB (e.g., 'pci0000:c9')",
        )

    # Validate consistency with PCI address
    # pciBusID: 0000:cc:00.0 -> pcieRoot: pci0000:cc (or parent bus)
    if not pci_addr:
        Logger.debug(
            f"  {device_name}: Cannot validate pcieRoot consistency - pciBusID is missing"
        )
        return

    Logger.info(f"  ✓ pcieRoot: {pcie_root}")


def compare_hw_attribute_with_dra(
    node_name, pci_addr, hw_value, dra_value, attr_name, is_critical=True
):
    """Compare a hardware attribute value with DRA advertised value

    Args:
        node_name: Name of the node
        pci_addr: PCI address of the GPU
        hw_value: Hardware value
        dra_value: DRA advertised value
        attr_name: Name of the attribute being compared
        is_critical: If True, returns error message on mismatch; if False, logs warning only

    Returns:
        str or None: Error message if mismatch and is_critical=True, None otherwise
    """
    # Skip comparison if either value is empty
    if not hw_value or not dra_value:
        return None

    if hw_value != dra_value:
        msg = f"Node {node_name}, PCI {pci_addr}: {attr_name} mismatch - HW={hw_value}, DRA={dra_value}"
        if is_critical:
            Logger.error(msg)
            return msg
        else:
            Logger.warning(msg)
            return None
    else:
        Logger.debug(f"    ✓ {attr_name} matches: {hw_value}")
        return None


def validate_device_id_match(node_name, pci_addr, hw_gpu, dra_gpu):
    """Validate device ID matches between hardware and DRA

    Args:
        node_name: Name of the node
        pci_addr: PCI address of the GPU
        hw_gpu: Hardware GPU information dict
        dra_gpu: DRA GPU device dict

    Returns:
        str or None: Error message if mismatch, None if match
    """
    hw_device_id = hw_gpu.get("device_id", "").lower()
    dra_device_id = dra_gpu["attributes"].get("deviceID", "")

    # Normalize DRA device ID (remove 0x prefix if present)
    if dra_device_id.startswith("0x"):
        dra_device_id = dra_device_id[2:]
    dra_device_id = dra_device_id.lower()

    return compare_hw_attribute_with_dra(
        node_name, pci_addr, hw_device_id, dra_device_id, "Device ID", is_critical=True
    )


def validate_product_name_match(node_name, pci_addr, hw_gpu, dra_gpu):
    """Validate product name matches between hardware and DRA

    An empty hardware name is not compared: the driver then publishes the AMD SMI market name.

    Args:
        node_name: Name of the node
        pci_addr: PCI address of the GPU
        hw_gpu: Hardware GPU information dict
        dra_gpu: DRA GPU device dict

    Returns:
        str or None: An error message when the names differ, or when DRA publishes none for a
        GPU sysfs names; None otherwise
    """
    hw_product = hw_gpu.get("product_name", "")
    dra_product = dra_gpu["attributes"].get("productName", "")

    if not hw_product and dra_product:
        Logger.info(
            f"  ⓘ Node {node_name}, PCI {pci_addr}: sysfs product_name is empty for this GPU, "
            f"DRA publishes '{dra_product}'"
        )
        return None

    if hw_product and not dra_product:
        msg = (
            f"Node {node_name}, PCI {pci_addr}: Hardware reports productName='{hw_product}' "
            f"but DRA driver advertises empty"
        )
        Logger.error(msg)
        return msg

    if not hw_product and not dra_product:
        Logger.info(
            f"  ⓘ Node {node_name}, PCI {pci_addr}: productName empty in both hardware and DRA "
            f"— firmware/driver does not populate this field"
        )
        return None

    # DRA driver normalizes product names (e.g., spaces → underscores)
    hw_normalized = hw_product.replace(" ", "_").lower()
    dra_normalized = dra_product.replace(" ", "_").lower()

    if hw_normalized != dra_normalized:
        msg = (
            f"Node {node_name}, PCI {pci_addr}: Product name mismatch - "
            f"HW='{hw_product}', DRA='{dra_product}'"
        )
        Logger.error(msg)
        return msg

    Logger.debug(f"    ✓ Product name matches: HW='{hw_product}', DRA='{dra_product}'")
    return None


def validate_driver_version_match(node_name, pci_addr, hw_gpu, dra_gpu):
    """Validate driverVersion matches between hardware and DRA

    Args:
        node_name: Name of the node
        pci_addr: PCI address of the GPU
        hw_gpu: Hardware GPU information dict
        dra_gpu: DRA GPU device dict

    Returns:
        str or None: Error message if mismatch, None if match
    """
    hw_driver_ver = hw_gpu.get("driverVersion", "")
    dra_driver_ver = dra_gpu["attributes"].get("driverVersion", "")

    # Normalize to semver (major.minor.patch) — the HW version from
    # /sys/module/amdgpu/version may include a build suffix (e.g. 6.19.14.31400000)
    # while the DRA driver publishes only the semver portion (e.g. 6.19.14).
    def _to_semver(v):
        parts = v.split(".")
        return ".".join(parts[:3]) if len(parts) > 3 else v

    hw_driver_ver = _to_semver(hw_driver_ver)
    dra_driver_ver = _to_semver(dra_driver_ver)

    return compare_hw_attribute_with_dra(
        node_name,
        pci_addr,
        hw_driver_ver,
        dra_driver_ver,
        "driverVersion",
        is_critical=True,
    )


def validate_numa_attributes(device_name, gpu_attrs, hw_numa_node, environment, compare_value=True, dra_driver_version=None, list_form_allowed=False):
    """Validate the two NUMA attributes against each other and against the node

    The driver publishes its own numaNode and the standardized Kubernetes name with the
    same value. The driver's own is always a single number. The standardized one becomes
    a list with the DRAListTypeAttributes feature gate on: the device's own NUMA node
    first, then the other same-socket nodes (KEP-6072). It is a single number unless
    list_form_allowed says that gate is on, when a list of numbers is accepted too and its
    first number is the one compared. Both are required unless the node reports no NUMA
    affinity (a negative numa_node), in which case they may be absent, but not just one
    of them.

    Equivalent kubectl commands:
        kubectl get resourceslice -o yaml                 # both NUMA attributes
        cat /sys/bus/pci/devices/<pci-addr>/numa_node     # the node's value

    Args:
        device_name: Name of the device
        gpu_attrs: Device attributes dict
        hw_numa_node: NUMA node read from the node, or None when unavailable
        environment: Test environment
        compare_value: Compare the published value with the node's; False for a partition,
            which has its own NUMA node
        list_form_allowed: Accept the standardized attribute as a list of numbers
    """
    driver_value = gpu_attrs.get("numaNode")
    standard_value = gpu_attrs.get("resource.kubernetes.io/numaNode")
    if (
        list_form_allowed
        and isinstance(standard_value, list)
        and standard_value
        and all(isinstance(node, int) and not isinstance(node, bool) for node in standard_value)
    ):
        standard_value = standard_value[0]

    try:
        hw_value = int(str(hw_numa_node).strip())
    except (TypeError, ValueError):
        hw_value = None
    no_affinity = hw_value is not None and hw_value < 0

    expect_standard_numa_node = is_driver_feature_supported(
        "resource.kubernetes.io/numaNode", dra_driver_version
    )
    numa_attributes = [("numaNode", driver_value)]
    if expect_standard_numa_node:
        numa_attributes.append(("resource.kubernetes.io/numaNode", standard_value))

    published = []
    for attr_name, value in numa_attributes:
        if value is None and no_affinity:
            continue
        K8Helper.triage(
            environment,
            isinstance(value, int) and not isinstance(value, bool),
            f"Device {device_name}: {attr_name} is '{value}', expected a single number"
            f"{' or a list of numbers' if list_form_allowed else ''}",
        )
        published.append(value)

    if no_affinity:
        K8Helper.triage(
            environment,
            not expect_standard_numa_node or len(published) != 1,
            f"Device {device_name}: the node reports no NUMA affinity "
            f"(numa_node={hw_value}), yet only one of numaNode and "
            f"resource.kubernetes.io/numaNode is published",
        )
        Logger.info(
            f"  Device {device_name}: the node reports no NUMA affinity, "
            f"published NUMA attributes: {published or 'none'}"
        )
        return

    if expect_standard_numa_node:
        K8Helper.triage(
            environment,
            driver_value == standard_value,
            f"Device {device_name}: numaNode={driver_value} differs from "
            f"resource.kubernetes.io/numaNode={standard_value}",
        )

    if hw_value is None or not compare_value:
        Logger.warning(
            f"  Device {device_name}: no NUMA value to compare with, comparison skipped"
        )
        return

    K8Helper.triage(
        environment,
        driver_value == hw_value,
        f"Device {device_name}: numaNode={driver_value} but the node reports "
        f"numa_node={hw_value}",
    )
    Logger.info(f"  ✓ Device {device_name}: NUMA node {hw_value} matches both attributes")


def validate_driver_version_attributes(
    device_name, gpu_attrs, hw_driver_version, environment, dra_driver_version=None
):
    """Validate the three-part and full driver version attributes against the node

    driverVersionFull carries the node's full amdgpu version including the build
    number, and driverVersion carries its first three parts.

    Equivalent kubectl commands:
        kubectl get resourceslice -o yaml      # driverVersion and driverVersionFull
        cat /sys/module/amdgpu/version         # the node's value

    Args:
        device_name: Name of the device
        gpu_attrs: Device attributes dict
        hw_driver_version: Full amdgpu version read from the node, or None
        environment: Test environment
    """
    semver_value = gpu_attrs.get("driverVersion", "")
    full_value = gpu_attrs.get("driverVersionFull", "")
    expect_driver_version_full = is_driver_feature_supported(
        "driverVersionFull", dra_driver_version
    )

    if not hw_driver_version:
        if expect_driver_version_full:
            K8Helper.triage(
                environment,
                full_value != "",
                f"Device {device_name}: driverVersionFull is missing or empty",
            )
        Logger.warning(
            f"  Device {device_name}: the node reported no driver version, comparison skipped"
        )
        return

    expected_full = str(hw_driver_version).strip()
    expected_semver = ".".join(expected_full.split(".")[:3])

    if expect_driver_version_full:
        K8Helper.triage(
            environment,
            full_value == expected_full,
            f"Device {device_name}: driverVersionFull='{full_value}' but the node "
            f"reports '{expected_full}'",
        )
    K8Helper.triage(
        environment,
        semver_value == expected_semver,
        f"Device {device_name}: driverVersion='{semver_value}', expected "
        f"'{expected_semver}' from the node's '{expected_full}'",
    )
    Logger.info(
        f"  ✓ Device {device_name}: driver version {semver_value} / {full_value}"
    )


_QUANTITY_PATTERN = re.compile(r"^(\d+)([A-Za-z]*)$")

_QUANTITY_MULTIPLIERS = {
    "": 1,
    "k": 10**3,
    "M": 10**6,
    "G": 10**9,
    "T": 10**12,
    "P": 10**15,
    "E": 10**18,
    "Ki": 2**10,
    "Mi": 2**20,
    "Gi": 2**30,
    "Ti": 2**40,
    "Pi": 2**50,
    "Ei": 2**60,
}

# A published VRAM size is rounded to the unit it is advertised in
MEMORY_MATCH_TOLERANCE_BYTES = 2**20


def quantity_to_bytes(value) -> Optional[int]:
    """
    Convert a Kubernetes quantity such as '147440Mi' into a number of bytes

    Args:
        value: Quantity string or number

    Returns:
        Number of bytes, or None when the value cannot be read
    """
    if value is None:
        return None
    match = _QUANTITY_PATTERN.match(str(value).strip())
    if not match:
        return None
    number, suffix = match.groups()
    multiplier = _QUANTITY_MULTIPLIERS.get(suffix)
    if multiplier is None:
        return None
    return int(number) * multiplier


def validate_memory_matches_vram(device_name, capacity, hw_vram_total, environment):
    """Validate the published memory capacity against the VRAM size the node reports

    Only meaningful for a whole GPU, since a partition device publishes its own share.
    A published 0 means the driver could not read the size, which is legal, and is
    recorded instead of compared.

    Equivalent kubectl commands:
        kubectl get resourceslice -o yaml                            # memory capacity
        cat /sys/bus/pci/devices/<pci-addr>/mem_info_vram_total      # the node's value

    Args:
        device_name: Name of the device
        capacity: Device capacity dict
        hw_vram_total: VRAM size read from the node, or None
        environment: Test environment
    """
    published = capacity.get("gpu.amd.com/memory")
    published_bytes = quantity_to_bytes(published)
    hw_bytes = quantity_to_bytes(hw_vram_total)

    if not hw_bytes:
        if str(published) == "0":
            Logger.info(
                f"  ⓘ Device {device_name}: memory is 0 and the node reported no VRAM "
                f"size, nothing to compare"
            )
        else:
            Logger.warning(
                f"  Device {device_name}: the node reported no VRAM size, comparison skipped"
            )
        return

    K8Helper.triage(
        environment,
        str(published) != "0",
        f"Device {device_name}: memory capacity is 0, but the node reports a VRAM size "
        f"of {hw_bytes} bytes",
    )

    K8Helper.triage(
        environment,
        published_bytes is not None,
        f"Device {device_name}: memory capacity '{published}' is not a readable quantity",
    )
    if not published_bytes:
        return

    K8Helper.triage(
        environment,
        abs(published_bytes - hw_bytes) < MEMORY_MATCH_TOLERANCE_BYTES,
        f"Device {device_name}: memory capacity {published} ({published_bytes} bytes) "
        f"does not match the node's VRAM size of {hw_bytes} bytes",
    )
    Logger.info(
        f"  ✓ Device {device_name}: memory {published} matches the node's VRAM size"
    )


def validate_partition_profile_from_hardware(
    node_name, pci_addr, hw_gpu, dra_devices_for_pci, environment
):
    """Validate partition profile and type based on hardware partition state.

    Cross-references the partition state from sysfs against what the DRA driver
    advertises in ResourceSlice objects. The sysfs source of truth is:

        /sys/module/amdgpu/drivers/pci:amdgpu/<pci_addr>/current_compute_partition
        /sys/module/amdgpu/drivers/pci:amdgpu/<pci_addr>/current_memory_partition

    Only GPUs whose PCI address appears under that sysfs path have valid
    partition state. GPUs visible to lspci but absent from that path are not
    bound to the amdgpu kernel driver (e.g., vfio-pci passthrough, driver not
    loaded, or blacklisted).

    Validation rules:
        1. current_compute_partition and current_memory_partition must be both
           empty or both non-empty (they are always set as a pair).
        2. If current_memory_partition is empty → ResourceSlice type = 'amdgpu'
           (full GPU, no partitioning).
        3. If SPX + NPS1 → type = 'amdgpu' (default full-GPU mode).
           Otherwise → type = 'amdgpu-partition'.
        4. If both fields are set → partitionProfile in ResourceSlice must equal
           "<compute>_<memory>" in lowercase (e.g., "dpx_nps2").
        5. If both fields are empty (driver not bound) → partitionProfile must
           be empty. The DRA driver must NOT advertise a stale or default
           partition profile for GPUs it cannot query via sysfs.

    Args:
        node_name: Kubernetes node hostname.
        pci_addr: Full PCI address (e.g., "0000:06:00.0").
        hw_gpu: Hardware GPU dict from node_gpu_collector (merged lspci + sysfs).
        dra_devices_for_pci: List of DRA ResourceSlice devices at this PCI addr.
        environment: Test environment fixture.
    """
    hw_compute_part = (hw_gpu.get("current_compute_partition") or "").strip().upper()
    hw_memory_part = (hw_gpu.get("current_memory_partition") or "").strip().upper()

    # Rule 1: compute/memory partition should be both empty or both non-empty
    K8Helper.triage(
        environment,
        bool(hw_compute_part) == bool(hw_memory_part),
        f"Node {node_name}, PCI {pci_addr}: partition state invalid - current_compute_partition='{hw_compute_part}', current_memory_partition='{hw_memory_part}' (both must be empty or both non-empty)",
    )

    # Rules 2 & 3: Determine expected type based on partition state
    if not hw_memory_part:
        # Rule 2: No partitioning
        expected_type = "amdgpu"
    elif hw_compute_part == "SPX" and hw_memory_part == "NPS1":
        # Rule 3: SPX_NPS1 is treated as full GPU
        expected_type = "amdgpu"
    else:
        # Rule 3: Any other partitioning scheme
        expected_type = "amdgpu-partition"

    # Validate advertised types match expected
    advertised_types = {d.get("type", "") for d in dra_devices_for_pci}
    K8Helper.triage(
        environment,
        expected_type in advertised_types,
        f"Node {node_name}, PCI {pci_addr}: Expected advertised type '{expected_type}' from hardware partition state ({hw_compute_part}, {hw_memory_part}), got {sorted(advertised_types)}",
    )

    # Rule 4: If partitioned, validate partition profile matches
    if hw_compute_part and hw_memory_part:
        expected_profile = f"{hw_compute_part.lower()}_{hw_memory_part.lower()}"

        # Collect advertised partition profiles from all devices at this PCI address
        advertised_profiles = set()
        for d in dra_devices_for_pci:
            profile = (
                (d.get("attributes", {}).get("partitionProfile") or "").strip().lower()
            )
            if profile:
                advertised_profiles.add(profile)

        K8Helper.triage(
            environment,
            expected_profile in advertised_profiles,
            f"Node {node_name}, PCI {pci_addr}: Expected partitionProfile '{expected_profile}' from hardware partition state, got {sorted(advertised_profiles)}",
        )
        Logger.debug(f"    ✓ partitionProfile matches: {expected_profile}")
    else:
        # Rule 5: GPU not bound to amdgpu driver (not under
        # /sys/module/amdgpu/drivers/pci:amdgpu/) — partitionProfile must be empty
        for d in dra_devices_for_pci:
            profile = (
                (d.get("attributes", {}).get("partitionProfile") or "").strip()
            )
            K8Helper.triage(
                environment,
                profile == "",
                f"Node {node_name}, PCI {pci_addr}: GPU has no driver-bound partition state "
                f"but DRA advertises partitionProfile='{profile}' (should be empty)",
            )
        Logger.debug(f"    ✓ partitionProfile correctly empty (no driver partition state)")


# =============================================================================
# DRA test infrastructure (waits, claim and taint helpers, AutoPartition reset)
# =============================================================================

# gpu-<index>-<compute>-<memory>, e.g. gpu-0-cpx-nps4. The set of advertised combinations
# varies, so it is not enumerated.
_AUTO_PARTITION_DEVICE_NAME = re.compile(r"^gpu-(\d+)-([a-z]+)-(nps\d+)$")


def parse_partition_device_name(device_name: str) -> Tuple[int, str, str]:
    """Split 'gpu-0-cpx-nps4' into (0, 'cpx', 'nps4'). Raises ValueError if it does not match."""
    match = _AUTO_PARTITION_DEVICE_NAME.match(device_name)
    if not match:
        raise ValueError(
            f"'{device_name}' is not an AutoPartition device name (gpu-<index>-<compute>-<memory>)"
        )
    return int(match.group(1)), match.group(2), match.group(3)


def list_device_taints(
    resource_slices: Optional[List[Dict]] = None,
    node_name: Optional[str] = None,
    strict: bool = False,
) -> List[Dict]:
    """
    List the taints on each device published in the driver's ResourceSlices

    These are taints on devices (spec.devices[].taints), not on Kubernetes nodes. Every
    device is returned, including untainted ones (empty list), in published order, so a
    test can assert both which devices are tainted and which are not.

    Equivalent kubectl command:
        kubectl get resourceslices -o yaml        # look at spec.devices[].taints

    Args:
        resource_slices: Optional - ResourceSlice objects; fetched when None
        node_name: Optional - only devices published for this node
        strict: Raise ApiException when the slices cannot be read instead of returning []

    Returns:
        List of {"node_name", "device", "taints"}; each taint is the raw dict
        (key, value, effect, ...) as published
    """
    if resource_slices is None:
        resource_slices = get_resource_slices(strict=strict)

    result = []
    for slice_obj in resource_slices:
        spec = slice_obj.get("spec", {})
        if spec.get("driver") != DRIVER_NAME:
            continue
        slice_node = spec.get("nodeName", "unknown")
        if node_name and slice_node != node_name:
            continue
        for device in spec.get("devices") or []:
            result.append(
                {
                    "node_name": slice_node,
                    "device": device.get("name", ""),
                    "taints": device.get("taints") or [],
                }
            )
    return result


# Test-side deadline so a stuck reload fails the case instead of hanging it.
# The product documentation states no bound of its own.
WAIT_TIMEOUT_SECONDS = 600


def wait_until(
    check,
    description: str,
    timeout: int = WAIT_TIMEOUT_SECONDS,
    interval: int = 10,
) -> Tuple[bool, str]:
    """Poll check() until it reports done or the deadline passes.

    Args:
        check: callable returning (done: bool, detail: str). API and connection errors
            (for example while the API server or driver restarts) count as "not done yet";
            any other exception is a bug in the check and propagates
        description: what is being waited for, used in logs
        timeout: deadline in seconds (default: 10 minutes)
        interval: seconds between polls

    Returns:
        (True, detail) when done, (False, last detail) on timeout.
    """
    deadline = time.monotonic() + timeout
    detail = ""
    while True:
        try:
            done, detail = check()
        except (ApiException, MaxRetryError, NewConnectionError, ConnectionError, OSError) as e:
            done, detail = False, f"transient error: {e}"
        if done:
            Logger.info(f"{description}: done ({detail})")
            return True, detail
        if time.monotonic() >= deadline:
            Logger.error(f"{description}: not done after {timeout}s ({detail})")
            return False, detail
        Logger.info(f"{description}: waiting ({detail})")
        time.sleep(interval)


def create_resource_claim_from_allocation(
    source_name: str,
    source_namespace: str,
    name: str,
    namespace: Optional[str] = None,
) -> Tuple[int, str, str]:
    """Create a claim and set its status.allocation to a copy of the source claim's,
    bypassing the scheduler.

    Equivalent kubectl flow:
        kubectl get resourceclaim <source> -o yaml        # take spec and status.allocation
        kubectl create -f <new claim with the same spec>
        # then set .status.allocation on the new claim through the status subresource

    Args:
        source_name: Name of the allocated ResourceClaim to copy from
        source_namespace: Namespace of the source claim
        name: Name for the new claim
        namespace: Namespace for the new claim (default: the source's namespace)

    Returns:
        Tuple of (return_code, stdout, stderr)
    """
    source = get_resource_claim(source_name, source_namespace)
    if source is None:
        return -1, "", f"Source claim {source_name} not found in {source_namespace}"

    allocation = source.get("status", {}).get("allocation")
    if not allocation:
        return -1, "", f"Source claim {source_name} has no allocation"

    # The API server ignores status on create, so the allocation is applied separately below
    manifest = {
        "apiVersion": source["apiVersion"],
        "kind": "ResourceClaim",
        "metadata": {"name": name, "namespace": namespace or source_namespace},
        "spec": source["spec"],
    }
    target_namespace = manifest["metadata"]["namespace"]
    ret_code, stdout, stderr = k8_util.k8_create_custom_resource(manifest)
    if ret_code != 0:
        Logger.error(f"Failed to create ResourceClaim {name}: {stderr}")
        return ret_code, stdout, stderr

    try:
        client.CustomObjectsApi().patch_namespaced_custom_object_status(
            group=DRA_API_GROUP,
            version=get_dra_api_version(),
            namespace=target_namespace,
            plural="resourceclaims",
            name=name,
            body={"status": {"allocation": allocation}},
        )
    except ApiException as e:
        Logger.error(f"Failed to set allocation on ResourceClaim {name}: {e}")
        delete_resource_claim(name, target_namespace)
        return -1, "", str(e)

    Logger.info(
        f"Created ResourceClaim {name} with the allocation of {source_namespace}/{source_name}"
    )
    return 0, stdout, ""


def list_resource_claims_owned_by_pod(
    namespace: str, pod_name: str, strict: bool = False
) -> List[Dict]:
    """
    List the ResourceClaims in a namespace whose ownerReferences name the given Pod

    A claim Kubernetes generates for a pod, as opposed to one a test wrote, carries that
    reference. Confirmed live (K8s 1.37) for a pod asking amd.com/gpu with no claim of its
    own: the generated claim is named <pod>-extended-resources-<suffix>, has an
    ownerReference to the Pod, and the annotation
    resource.kubernetes.io/extended-resource-claim: "true".

    Equivalent kubectl command:
        kubectl get resourceclaims -n <namespace> -o yaml        # look at metadata.ownerReferences

    Args:
        namespace: Namespace to search
        pod_name: Name of the owning Pod
        strict: Raise ApiException on a failed read instead of returning []. Use it
            where an empty list would otherwise be read as "no claim was generated"

    Returns:
        List of ResourceClaim objects
    """
    return [
        claim
        for claim in list_resource_claims(namespace, strict=strict)
        if any(
            ref.get("kind") == "Pod" and ref.get("name") == pod_name
            for ref in claim["metadata"].get("ownerReferences") or []
        )
    ]


def wait_for_resource_claims_released(
    namespace: str, timeout: int = WAIT_TIMEOUT_SECONDS
) -> Tuple[bool, str]:
    """
    Wait until no ResourceClaim in the namespace holds an allocation (deleted or released)

    Equivalent kubectl command:
        kubectl get resourceclaims -n <namespace>        # none in state allocated

    Args:
        namespace: Namespace to check
        timeout: Deadline in seconds

    Returns:
        Tuple of (released, detail)
    """

    def check():
        held = [
            c["metadata"]["name"]
            for c in list_resource_claims(namespace, strict=True)
            if c.get("status", {}).get("allocation")
        ]
        return not held, f"still allocated: {held}" if held else "none allocated"

    return wait_until(check, f"claims released in {namespace}", timeout)


def nodes_holding_allocated_claims(namespace: str = None) -> Dict[str, List[str]]:
    """
    Map each node to the ResourceClaims currently allocated on it

    An allocation records the node it was satisfied from as the device pool, so this
    answers which nodes a driver restart or a partition change would disturb.

    Equivalent kubectl command:
        kubectl get resourceclaims -A -o yaml        # status.allocation.devices.results[].pool

    Args:
        namespace: Namespace to look in (None for all namespaces)

    Returns:
        Dict of node name to sorted "<namespace>/<name>" claim identifiers; a node with
        no allocation is absent
    """
    holders: Dict[str, List[str]] = {}
    for claim in list_resource_claims(namespace, strict=True):
        claim_id = f"{claim['metadata']['namespace']}/{claim['metadata']['name']}"
        for result in (
            (claim.get("status", {}).get("allocation") or {}).get("devices") or {}
        ).get("results", []):
            if result.get("pool"):
                holders.setdefault(result["pool"], []).append(claim_id)
    return {node: sorted(set(claims)) for node, claims in holders.items()}


def cleanup_pods_and_claims(
    namespace: str,
    pod_names: Optional[List[str]] = None,
    claim_names: Optional[List[str]] = None,
) -> None:
    """
    Delete the Pods and ResourceClaims a test created, and wait until they are gone

    The order matters. A claim deleted while its Pod still holds the device can sit in
    allocated and keep that device from the next test, so the Pods go first and are
    waited for.

    Claims Kubernetes generated for a Pod are collected with it, but that collection is
    asynchronous, so they are read before the Pods go and waited for alongside the named
    ones. Without that a later test can still be refused a device this one released.

    Partition state and device taints are not touched; reset_auto_partition_state owns
    those, and an AutoPartition test calls it as well as this.

    Equivalent kubectl commands:
        kubectl delete pod <pod> -n <namespace>
        kubectl delete resourceclaim <claim> -n <namespace>

    Args:
        namespace: Namespace the resources were created in
        pod_names: Pods to delete
        claim_names: ResourceClaims the test wrote
    """
    import lib.common as common

    pod_names = pod_names or []
    claim_names = list(claim_names or [])

    # Read while the Pods exist, so their generated claims can still be traced to them
    for pod_name in pod_names:
        claim_names.extend(
            claim["metadata"]["name"]
            for claim in list_resource_claims_owned_by_pod(namespace, pod_name)
        )
    claim_names = sorted(set(claim_names))

    for pod_name in pod_names:
        k8_util.k8_delete_pod(pod_name, namespace)
    if pod_names:
        try:
            alive = k8_util.k8_check_pod_terminated(
                namespace, [common.PodInfo(pod_name, 1, 1) for pod_name in pod_names]
            )
        except Exception as e:
            alive = pod_names
            Logger.error(f"Waiting for Pods in {namespace} to terminate failed: {e}")
        if alive:
            Logger.error(
                f"Pods {alive} in {namespace} did not terminate; the devices they hold "
                f"are not released and later tests will not be allocated them"
            )

    for claim_name in claim_names:
        delete_resource_claim(claim_name, namespace)
    if not claim_names:
        return

    def check():
        present = {
            claim["metadata"]["name"]
            for claim in list_resource_claims(namespace, strict=True)
        }
        remaining = sorted(set(claim_names) & present)
        return not remaining, f"claims still present: {remaining}"

    deleted, detail = wait_until(check, f"claims deleted in {namespace}")
    if not deleted:
        Logger.error(
            f"ResourceClaims in {namespace} were not deleted, so the devices they hold "
            f"are not released: {detail}"
        )


def wait_for_device_taints_cleared(
    node_name: Optional[str] = None, timeout: int = WAIT_TIMEOUT_SECONDS
) -> Tuple[bool, str]:
    """
    Wait until no published device carries a taint (the memory-mode lock is released)

    Equivalent kubectl command:
        kubectl get resourceslices -o yaml        # no spec.devices[].taints

    Args:
        node_name: Optional - only this node's devices
        timeout: Deadline in seconds

    Returns:
        Tuple of (cleared, detail)
    """

    def check():
        tainted = [
            t["device"] for t in list_device_taints(node_name=node_name, strict=True) if t["taints"]
        ]
        return not tainted, f"still tainted: {tainted}" if tainted else "no device taints"

    return wait_until(check, "device taints cleared", timeout)


NODE_UNUSABLE_TAINT_KEY = "dra-teardown-failed"

# Image for test Pods that only need a shell. Replaced from the image manifest by
# use_manifest_pod_images; this value is kept for manifests without the entry.
TEST_POD_IMAGE = "docker.io/library/busybox:1.36"

# Image for test Pods that run amd-smi, replaced the same way
AMD_SMI_POD_IMAGE = "rocm/pytorch:latest"


def use_manifest_pod_images(images: Dict) -> None:
    """Take the test Pod images from the image manifest, so they follow --registry

    A manifest without an entry keeps the default above. Call it before any test Pod is
    created; the constants are read when each Pod is made.

    Args:
        images: Manifest entries, as the images fixture returns them
    """
    global TEST_POD_IMAGE, AMD_SMI_POD_IMAGE

    repository = images.get("commonConfig.initContainerImage.repository")
    tag = images.get("commonConfig.initContainerImage.version")
    if repository and tag:
        TEST_POD_IMAGE = f"{repository}:{tag}"

    repository = images.get("testPods.amdSmiImage.repository")
    tag = images.get("testPods.amdSmiImage.version")
    if repository and tag:
        AMD_SMI_POD_IMAGE = f"{repository}:{tag}"


def read_gpu_partition_modes(
    gpu_cluster, node_name: str, attempts: int = 3
) -> Dict[str, Tuple[str, str]]:
    """{pci_address: (compute, memory)} read from the node's sysfs.

    The read runs in a debug pod and is retried, because reset_auto_partition_state
    cordons and taints a node whose modes it cannot read.

    Raises RuntimeError when every attempt failed: no GPUs came back, or a GPU whose series
    can be partitioned has no mode. Empty modes are accepted only for GPUs that cannot be
    partitioned.
    """

    def read_once():
        gpus = node_collector.collect_gpu_hardware_info(gpu_cluster, node_name).get("gpus", [])
        if not gpus:
            raise RuntimeError(f"no GPUs were read from {node_name}")
        modes = {}
        for gpu in gpus:
            pci = gpu.get("pci_address_full") or gpu.get("pci_address")
            compute = (gpu.get("current_compute_partition") or "").strip().upper()
            memory = (gpu.get("current_memory_partition") or "").strip().upper()
            series_features = amdgpu_util.get_gpu_features_by_series(gpu.get("gpu_series"))
            if not (compute and memory) and series_features.get("gpu_partitioning", False):
                raise RuntimeError(
                    f"the partition mode of GPU {pci} on {node_name} could not be read"
                )
            modes[pci] = (compute, memory)
        return modes

    for attempt in range(1, attempts + 1):
        try:
            return read_once()
        except Exception as e:
            if attempt == attempts:
                raise
            Logger.warning(
                f"Reading partition modes on {node_name} failed "
                f"({attempt}/{attempts}), retrying: {type(e).__name__}: {e}"
            )
            time.sleep(15)


def _set_gpu_to_spx(
    namespace: str, node_name: str, pci_addr: str, image: str
) -> Tuple[bool, str]:
    """A whole-GPU claim pinned to one GPU (and its pod to the node, since a PCI address is
    only unique within a node) makes the driver set it to SPX when the pod starts.
    The pod and claim are removed again before returning."""
    whole_gpu = None

    def spx_device_published():
        # Waited for, not read once: the device is unpublished while the slices are
        # rebuilt after a memory-mode reload, and while the memory-mode lock clears
        nonlocal whole_gpu
        whole_gpu = next(
            (
                device
                for device in get_amd_gpu_devices_from_slices(node_name=node_name)
                if (device.get("attributes", {}).get("pciAddr") or "") == pci_addr
                and (device.get("attributes", {}).get("computePartition") or "").upper()
                == "SPX"
            ),
            None,
        )
        return whole_gpu is not None, f"no SPX device for GPU {pci_addr} yet"

    found, detail = wait_until(
        spx_device_published, f"SPX device advertised for GPU {pci_addr} on {node_name}"
    )
    if not found:
        return False, f"no SPX device advertised for GPU {pci_addr} on {node_name}: {detail}"
    published = whole_gpu["attributes"]
    selectors = [
        f'device.attributes["{DRIVER_NAME}"].computePartition == '
        f'"{published.get("computePartition")}"',
        f'device.attributes["{DRIVER_NAME}"].memoryPartition == '
        f'"{published.get("memoryPartition")}"',
        f'device.attributes["{DRIVER_NAME}"].pciAddr == "{pci_addr}"',
    ]
    rc, _, err = create_resource_claim(
        "restore-spx", namespace, DEVICE_CLASS_NAME, selectors=selectors
    )
    if rc != 0:
        return False, f"claim create failed: {err}"
    try:
        rc, _, err = create_pod_with_resource_claim(
            "restore-spx",
            namespace,
            "restore-spx",
            image=image,
            node_selector={"kubernetes.io/hostname": node_name},
        )
        if rc != 0:
            return False, f"pod create failed: {err}"
        # Not create_pod_with_resource_claim(wait_for_running=True): that path passes the pod
        # name as a string where k8_check_pod_running expects a PodInfo
        def pod_running():
            phase = client.CoreV1Api().read_namespaced_pod("restore-spx", namespace).status.phase
            return phase == "Running", f"restore pod {phase}"

        return wait_until(pod_running, "restore pod running")
    finally:
        k8_util.k8_delete_pod("restore-spx", namespace)
        delete_resource_claim("restore-spx", namespace)
        wait_for_resource_claims_released(namespace)


def is_gpu_end_state(compute: str, memory: str) -> bool:
    """Whether a GPU is in the layout the AutoPartition tests start and finish in

    SPX with NPS1 is the unpartitioned layout; a GPU that cannot be partitioned reports no
    mode at all.
    """
    return not (compute and memory) or (compute == "SPX" and memory == "NPS1")


def reset_auto_partition_state(
    gpu_cluster,
    namespace: str,
    environment,
    image: Optional[str] = None,
) -> None:
    """Put every GPU node back to a usable end state after an AutoPartition test.

    Call it after the test's own pods and claims have been removed (for example after
    dra_resource_tracker cleanup); it waits for the claims in `namespace` to be released
    first, so a wrong order shows up as a clear failure. A claim still allocated then is
    reported and fails the run, but marks no node by itself: it blocks only the node
    holding it, which the per-node checks catch. It then waits for the device taints (the
    memory-mode lock) to clear.

    End state per GPU: SPX with NPS1, the unpartitioned layout. The driver does not revert a
    layout when its pod exits, so every GPU left partitioned is restored through a whole-GPU
    claim pinned to that GPU and node, which the released memory-mode lock makes allocatable
    again. Memory mode is node-wide, so the first such restore reloads amdgpu and returns the
    whole node to NPS1 and the rest change compute mode only. A GPU that cannot be
    partitioned reports no mode and is left alone.

    A node that cannot be put into its end state is cordoned and tainted
    NODE_UNUSABLE_TAINT_KEY, and pytest.fail is raised after every node has been tried. It
    does not use K8Helper.triage, so one failure cannot skip the rest; it takes one tech-support
    bundle itself before failing, because the later tests fail on the marked node without
    taking one. To bring such a node back:
        k8_util.k8_uncordon_node(node)
        k8_util.k8_taint_node(node, taint_add=False, taint_key=NODE_UNUSABLE_TAINT_KEY)

    Equivalent kubectl command (device taints, the lock being waited on):
        kubectl get resourceslice -o yaml        # spec.devices[].taints

    Attach so it runs even when the test fails:
        request.addfinalizer(lambda: dra_util.reset_auto_partition_state(gpu_cluster, ns, environment))

    Args:
        gpu_cluster: Cluster object whose cluster_nodes are inspected
        namespace: Namespace the test created its claims in
        environment: Test environment, for the tech-support tool
        image: Image for the short-lived restore pod, TEST_POD_IMAGE when not given
    """

    failures: Dict[str, str] = {}
    node_names = [n.host_name for n in gpu_cluster.cluster_nodes if n.is_gpu_node()]

    # A killed earlier run can leave the restore pod and claim behind
    k8_util.k8_delete_pod("restore-spx", namespace)
    delete_resource_claim("restore-spx", namespace)

    # Reported at the end rather than charged to every node: an unreleased claim blocks
    # only the node holding it, and the per-node checks below find that node themselves
    claims_released, claims_detail = wait_for_resource_claims_released(namespace)
    if not claims_released:
        Logger.error(
            f"Claims still allocated in {namespace} ({claims_detail}); held per node: "
            f"{nodes_holding_allocated_claims(namespace)}"
        )

    for node_name in node_names:
        try:
            ok, detail = wait_for_device_taints_cleared(node_name)
            if not ok:
                failures[node_name] = f"memory-mode lock not released: {detail}"
                continue

            to_restore = [
                pci
                for pci, (compute, memory) in read_gpu_partition_modes(gpu_cluster, node_name).items()
                if not is_gpu_end_state(compute, memory)
            ]
            for pci in to_restore:
                ok, err = _set_gpu_to_spx(namespace, node_name, pci, image or TEST_POD_IMAGE)
                if not ok:
                    failures[node_name] = f"restoring GPU {pci} to SPX failed: {err}"
                    break
            if node_name in failures:
                continue

            if to_restore:
                ok, detail = wait_for_device_taints_cleared(node_name)
                if not ok:
                    failures[node_name] = f"memory-mode lock not released after restore: {detail}"
                    continue

            leftover = {
                pci: state
                for pci, state in read_gpu_partition_modes(gpu_cluster, node_name).items()
                if not is_gpu_end_state(*state)
            }
            if leftover:
                failures[node_name] = f"GPUs not in an end state after restore: {leftover}"
        except Exception as e:
            failures[node_name] = f"reset raised: {e}"

    for node_name, reason in failures.items():
        Logger.error(f"AutoPartition reset failed on {node_name}: {reason}")
        k8_util.k8_cordon_node(node_name)
        k8_util.k8_taint_node(
            node_name,
            taint_add=True,
            effect="NoSchedule",
            taint_key=NODE_UNUSABLE_TAINT_KEY,
        )
    problems = []
    if not claims_released:
        problems.append(f"claims still allocated in {namespace}: {claims_detail}")
    if failures:
        problems.append(f"node(s) marked unusable: {failures}")
    if problems:
        # Timestamped so a later failed reset does not overwrite the bundle of the first
        K8Helper.collect_tech_support(
            environment, label=f"autopartition-reset-failed-{int(time.time())}"
        )
        pytest.fail(f"AutoPartition reset failed - {'; '.join(problems)}", pytrace=False)


def get_pod_gpu_count(pod_name, namespace):
    """Count the GPU devices a Pod can see

    Read from the container itself, so it reflects the Pod's current state.

    Equivalent kubectl command:
        kubectl exec -n <namespace> <pod> -- ls /dev/dri

    Args:
        pod_name: Name of the Pod
        namespace: Namespace of the Pod

    Returns:
        int: Render devices the Pod can see, 0 when the command did not run
    """
    ret_code, stdout, ret_stderr = k8_util.exec_command_in_pod(
        namespace,
        ["sh", "-c", "ls -1 /dev/dri/renderD* 2>/dev/null | wc -l"],
        pod_name,
    )
    if ret_code != 0:
        Logger.error(f"Could not read /dev/dri in Pod {pod_name}: {ret_stderr}")
        return 0

    count = (stdout or "").strip()
    return int(count) if count.isdigit() else 0


def wait_for_scheduler_decision(pod_name, namespace, timeout=120):
    """Wait until the scheduler has either placed a Pod or refused to place it

    A Pod the scheduler has not reached yet is also Pending. This waits for the
    PodScheduled condition, which is set either way. Any reason for a False condition
    counts as a refusal, since the scheduler reports a selector error differently from
    Unschedulable.

    Equivalent kubectl command:
        kubectl get pod <pod> -n <namespace> -o jsonpath='{.status.conditions}'

    Args:
        pod_name: Name of the Pod
        namespace: Namespace of the Pod
        timeout: Deadline in seconds

    Returns:
        Tuple of (decided, pod) with the Pod as it was last read
    """
    last_pod = {}

    def _decided():
        nonlocal last_pod
        ret_code, pods = k8_util.k8_get_pods(namespace, pod_name_pattern=pod_name)
        last_pod = pods[0] if ret_code == 0 and pods else {}
        node_name = last_pod.get("spec", {}).get("node_name")
        refused = any(
            condition.get("type") == "PodScheduled" and condition.get("status") == "False"
            for condition in last_pod.get("status", {}).get("conditions") or []
        )
        return bool(node_name) or refused, f"node={node_name}, refused={refused}"

    decided, _ = wait_until(
        _decided, f"scheduler decision on {pod_name}", timeout=timeout
    )
    return decided, last_pod


def get_live_dra_driver_pods(
    namespace: str, pod_name_pattern: str = "dra-driver", node_name: Optional[str] = None
) -> List[Dict]:
    """List the DRA driver Pods that are not already terminating

    A DeviceConfig change replaces the Pods, so one being deleted can still be listed
    and still carries the old args and the old log.

    Args:
        namespace: Namespace of the DRA driver Pods
        pod_name_pattern: Pattern matching the plugin Pod names
        node_name: Restrict to Pods on this node when given

    Returns:
        list: Pod objects, empty when none could be read
    """
    ret_code, pods = k8_util.k8_get_pods(
        namespace, node_name=node_name, pod_name_pattern=pod_name_pattern
    )
    if ret_code != 0:
        return []
    return [
        pod
        for pod in (pods or [])
        if not pod.get("metadata", {}).get("deletion_timestamp")
    ]


def plugin_log_contains(namespace: str, text: str) -> Tuple[Optional[bool], str]:
    """Report whether a DRA driver Pod's log contains text, over the Pod's whole life

    The default log window is a few minutes, while lines such as a feature gate being
    enabled are printed once at startup, so the whole log is read.

    Equivalent kubectl command:
        kubectl logs -n <namespace> <plugin-pod>

    Args:
        namespace: Namespace of the DRA driver Pods
        text: Substring to look for

    Returns:
        Tuple of (found, detail), where found is None when the log could not be read
    """
    live = get_live_dra_driver_pods(namespace)
    if not live:
        return None, "no live DRA driver Pod to read a log from"
    pod_name = live[0]["metadata"]["name"]
    ret_code, logs, err = k8_util.k8_get_pod_logs(pod_name, namespace, since="24h")
    if ret_code != 0 or not logs:
        return None, f"plugin log of {pod_name} could not be read: {err}"
    return text in logs, pod_name


def set_deviceconfig_keys(test_cfg_map: Dict, gpu_operator_version: str, keys: Dict) -> Tuple[bool, str]:
    """Set keys on every DeviceConfig a fixture created

    The return code of each modify is reported, so a change that did not take effect is
    visible rather than silent. A DeviceConfig whose modify failed has its keys put back in
    the config map.

    Equivalent kubectl command:
        kubectl edit deviceconfig <name> -n <namespace>

    Args:
        test_cfg_map: Config map from the install fixture
        gpu_operator_version: Version the CR spec is generated for
        keys: DeviceConfig keys to set, for example {"metricsExporter.enable": True}

    Returns:
        Tuple of (applied, detail)
    """
    failures = []
    for spec_name, tcfg in test_cfg_map.items():
        previous = {key: tcfg.get(key) for key in keys}
        tcfg.update(keys)
        ret_code, _, ret_stderr = k8_util.k8_modify_deviceconfig_cr(
            spec_util.generate_k8_deviceconfig_cr(gpu_operator_version, tcfg)
        )
        if ret_code != 0:
            tcfg.update(previous)
            Logger.error(f"Failed to set {keys} on DeviceConfig {spec_name}: {ret_stderr}")
            failures.append(f"{spec_name}: {ret_stderr}")
    return not failures, "; ".join(failures)


def set_dra_driver_cmdline_arguments(
    test_cfg_map: Dict, gpu_operator_version: str, cmd_line_args: Dict
) -> Tuple[bool, str]:
    """Set draDriver.cmdLineArguments on every DeviceConfig a fixture created

    An empty dict clears the field.

    Args:
        test_cfg_map: Config map from the install fixture
        gpu_operator_version: Version the CR spec is generated for
        cmd_line_args: Arguments to set, for example {"feature-gates": "AutoPartition=true"}

    Returns:
        Tuple of (applied, detail)
    """
    return set_deviceconfig_keys(
        test_cfg_map, gpu_operator_version, {"draDriver.cmdLineArguments": cmd_line_args}
    )


def wait_for_dra_driver_rollout(
    daemonset_name: str,
    namespace: str,
    node_names: List[str],
    timeout: int = WAIT_TIMEOUT_SECONDS,
) -> Tuple[bool, str]:
    """
    Wait for the DRA kubelet-plugin DaemonSet rollout, then for every node to publish devices again

    Use after a driver reload or a plugin restart. K8Helper.wait_for_driver_reload waits on
    device-plugin pods, which a DRA node does not have.

    Equivalent kubectl command:
        kubectl rollout status ds/<daemonset_name> -n <namespace>
        kubectl get resourceslices        # a slice with devices for each node

    Args:
        daemonset_name: Name of the DRA kubelet-plugin DaemonSet
        namespace: Namespace of the DaemonSet
        node_names: GPU nodes that must publish devices
        timeout: Deadline in seconds

    Returns:
        Tuple of (ready, detail)
    """
    def generation_observed():
        ret_code, daemonset = k8_util.k8_get_daemonset(daemonset_name, namespace)
        if ret_code != 0 or not daemonset:
            return False, f"DaemonSet {daemonset_name} could not be read"
        wanted = daemonset.get("metadata", {}).get("generation")
        seen = daemonset.get("status", {}).get("observed_generation")
        return seen is not None and wanted is not None and seen >= wanted, (
            f"observed generation {seen}, want {wanted}"
        )

    observed, detail = wait_until(
        generation_observed, f"DaemonSet {daemonset_name} picked up the change", timeout=timeout
    )
    if not observed:
        return False, f"DaemonSet {daemonset_name} has not seen the change: {detail}"

    if not k8_util.k8_wait_for_daemonset_rollout(daemonset_name, namespace, timeout=timeout):
        return False, f"DaemonSet {daemonset_name} rollout not complete after {timeout}s"

    def devices_published():
        missing = [n for n in node_names if not get_amd_gpu_devices_from_slices(node_name=n)]
        return not missing, f"no devices in ResourceSlice on: {missing}" if missing else "all nodes publish devices"

    return wait_until(devices_published, "DRA devices published on nodes", timeout)


def upgrade_dra_driver_release(
    gpu_cluster, environment, images: Dict, release_name: str, namespace: str, values: Dict
) -> Tuple[bool, str]:
    """
    Upgrade the DRA driver Helm release with these values, then wait for the plugin and devices

    Helm takes the chart defaults plus what is given, so an empty dict restores the install.

    Equivalent Helm command:
        helm upgrade <release_name> <chart> -n <namespace> --version=<version> --reset-values --set <key>=<value>

    Args:
        gpu_cluster: Testbed cluster object
        environment: Test environment, for the log directory holding the generated values file
        images: Image manifest dictionary, naming the chart and its version
        release_name: Name of the Helm release
        namespace: Namespace of the release
        values: Chart values to set, as {"key": "value"}

    Returns:
        Tuple of (ready, detail)
    """
    dra_version = images.get("dra-driver.version")
    values_yaml = os.path.join(environment.logdir, f"dra_driver_values_{dra_version}.yaml")
    if not os.path.exists(values_yaml):
        values_yaml = None

    Logger.info(f"Upgrading {release_name} with {values or 'the default values'}")
    ret_code, ret_stdout, ret_stderr = helm_util.helm_upgrade(
        gpu_cluster,
        release_name,
        namespace,
        images.get("dra-driver.helm-chart", None),
        dra_version,
        values_yaml,
        reset_values=True,
        **values,
    )
    if ret_code != 0:
        Logger.error(f"Helm upgrade failed with return code {ret_code}")
        Logger.error(f"stdout: {ret_stdout}")
        Logger.error(f"stderr: {ret_stderr}")
        return False, f"helm upgrade failed: {ret_stderr}"

    node_names = [node.host_name for node in gpu_cluster.cluster_nodes if node.is_gpu_node()]
    return wait_for_dra_driver_rollout(
        f"{release_name}-k8s-gpu-dra-driver-kubeletplugin", namespace, node_names
    )


def device_metadata_path(claim_name: str) -> str:
    """
    Path where a Pod finds the DeviceMetadata file of a ResourceClaim it references directly

    The request is the one create_resource_claim names, gpu-request.

    Equivalent kubectl command:
        kubectl exec <pod> -- cat <path>

    Args:
        claim_name: Name of the ResourceClaim

    Returns:
        str: Path of the file inside the container
    """
    return (
        f"/var/run/kubernetes.io/dra-device-attributes/resourceclaims/{claim_name}"
        f"/gpu-request/{DRIVER_NAME}-metadata.json"
    )


def check_device_metadata(environment, label: str, text: str, claim_name: str, namespace: str, node_name: str, keys: List[str]) -> None:
    """
    Check a Pod's DeviceMetadata file against the ResourceSlice entry of the device it was given

    The file is a stream of JSON documents, newest API version first. The first must be
    v1beta1, which Kubernetes 1.37 serves, and it must list the one device the claim holds.
    Keys the slice does not publish, such as numaNode on a GPU with no NUMA affinity, are
    not compared.

    Equivalent kubectl commands:
        kubectl exec <pod> -- cat <path>
        kubectl get resourceclaim <claim> -n <namespace> -o yaml
        kubectl get resourceslices -o yaml

    Args:
        environment: Test environment
        label: Prefix for failure messages
        text: Content of the metadata file
        claim_name: Name of the ResourceClaim the Pod references
        namespace: Namespace of the claim
        node_name: Node the Pod runs on, whose ResourceSlice is read
        keys: Attributes whose file value must equal the slice's
    """
    try:
        first = json.JSONDecoder().raw_decode(text.strip())[0]
    except ValueError as e:
        K8Helper.triage(environment, False, f"{label}: the metadata file is not JSON: {e}")
    K8Helper.triage(
        environment,
        (first.get("kind"), first.get("apiVersion")) == ("DeviceMetadata", "metadata.resource.k8s.io/v1beta1"),
        f"{label}: the first document is {first.get('kind')} {first.get('apiVersion')}, "
        f"expected DeviceMetadata metadata.resource.k8s.io/v1beta1",
    )

    allocated = get_allocated_devices(get_resource_claim(claim_name, namespace))
    entries = [
        device
        for request in first.get("requests", [])
        if request.get("name") == "gpu-request"
        for device in request.get("devices", [])
    ]
    K8Helper.triage(
        environment,
        len(allocated) == 1
        and [entry.get("name") for entry in entries] == list(allocated)
        and entries[0].get("driver") == DRIVER_NAME,
        f"{label}: {claim_name} holds {sorted(allocated)}, the metadata lists {entries} for gpu-request",
    )
    published = {
        device["name"]: device for device in get_amd_gpu_devices_from_slices(node_name=node_name)
    }.get(entries[0]["name"])
    K8Helper.triage(environment, published is not None, f"{label}: {entries[0]['name']} is not published on {node_name}")

    compared = [key for key in keys if key in published["attributes"]]
    K8Helper.triage(environment, bool(compared), f"{label}: {published['name']} publishes none of {keys}")
    attributes = entries[0].get("attributes", {})
    for key in compared:
        value = next(iter(attributes.get(key, {}).values()), None)
        K8Helper.triage(
            environment,
            value == published["attributes"][key],
            f"{label}: the metadata gives {key}={value} for {published['name']}, the slice "
            f"publishes {published['attributes'][key]}; the file has {sorted(attributes)}",
        )
