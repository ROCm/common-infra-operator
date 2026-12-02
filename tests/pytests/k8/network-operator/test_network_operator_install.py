#!/usr/bin/env python3

'''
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
'''

"""
E2E install test for AMD Network Operator.

Exercises the full install fixture chain:
  gpu_cluster → gpu_operator_install → network_operator_install

Verifies that after installation:
  - K8s: The Helm release is present and deployed.
  - OpenShift: The OLM CSV is healthy (Succeeded state).
  - The operator namespace exists in the cluster.
  - The NetworkConfig CRD is discoverable.
  - The controller-manager pod is running.
"""
import json
import logging
import pytest
import lib.helm_util as helm_util
import lib.k8_util as k8_util
import lib.olm_util as olm_util
from lib.common import TestbedType
from lib.util import K8Helper
from lib.nic_util import discover_networkconfig_crd

LOG = logging.getLogger(__name__)


def test_network_operator_install(
    gpu_cluster,
    network_operator_release_name,
    network_operator_install,
    environment,
):
    """Verify network-operator is deployed via Helm (K8s) or OLM (OpenShift)."""
    nic_node_count = len([n for n in gpu_cluster.cluster_nodes if n.is_nic_node()])
    K8Helper.watch_for_daemon_rollout(
        environment, environment.network_operator_namespace, nic_node_count
    )

    # Detect installation method by checking what's actually installed
    # Try Helm first (K8s), then fall back to OLM (OpenShift)
    ret_code, ret_stdout, ret_stderr = helm_util.helm_list(
        gpu_cluster, environment.network_operator_namespace
    )
    
    helm_deployed = False
    if ret_code == 0:
        try:
            for chart in json.loads(ret_stdout):
                if chart['name'] == network_operator_release_name and chart['status'] == 'deployed':
                    helm_deployed = True
                    break
        except (json.JSONDecodeError, KeyError):
            pass
    
    if helm_deployed:
        # K8s Helm installation verified
        K8Helper.triage(
            environment, True,
            f"Helm release '{network_operator_release_name}' deployed"
        )
    else:
        # No Helm release found - check for OLM installation (OpenShift)
        healthy = olm_util.olm_verify_healthy(
            environment.network_operator_namespace,
            network_operator_release_name
        )
        K8Helper.triage(
            environment, healthy,
            f"Installation not found: Helm release not deployed and OLM CSV not healthy"
        )

    ret_code, namespaces = k8_util.k8_get_namespaces()
    K8Helper.triage(environment, ret_code == 0, "Failed to list k8 namespaces")
    ns_found = any(
        ns['metadata']['name'] == environment.network_operator_namespace
        for ns in namespaces
    )
    K8Helper.triage(
        environment, ns_found,
        f"Namespace '{environment.network_operator_namespace}' not found in cluster"
    )

    # Verify all pods in the network-operator namespace are actually Running.
    # Helm reporting 'deployed' only means the chart was applied; it does not
    # guarantee images pulled and containers started successfully.
    # ignore_completed=True: on OpenShift, OLM bundle pods and system jobs
    # (revision-pruner, periodic-gathering) legitimately end in Succeeded —
    # they must not be counted as failures.
    pods_ready = k8_util.k8_wait_for_pods_ready(
        environment.network_operator_namespace, timeout=300, ignore_completed=True
    )
    K8Helper.triage(
        environment, pods_ready,
        f"One or more pods in namespace '{environment.network_operator_namespace}' "
        f"failed to reach Running state within 300s"
    )


def test_network_operator_crd(
    gpu_cluster,
    network_operator_install,
    environment,
):
    """Verify the NetworkConfig CRD is present after network-operator installation."""
    try:
        group, version, plural = discover_networkconfig_crd()
        LOG.info("NetworkConfig CRD: %s/%s (%s)", group, version, plural)
        K8Helper.triage(environment, True, "NetworkConfig CRD discovered")
    except RuntimeError as exc:
        K8Helper.triage(environment, False, f"NetworkConfig CRD not found: {exc}")
