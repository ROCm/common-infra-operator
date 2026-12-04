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
Pytest configuration for network-operator functional tests.
"""

import logging
import os
import time
from pathlib import Path
import pytest
from kubernetes import client as k8s_client
import lib.k8_util as k8_util
import lib.spec_util as spec_util
from lib.k8_util import k8_lib_init
from lib.nic_util import list_networkconfigs_custom, discover_networkconfig_crd
from lib.util import K8Helper


LOG = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent



NAD_DIR = BASE_DIR / "resources" / "nad"
WORKLOAD_DIR = BASE_DIR / "resources" / "workload"
IPPOOL_DIR = BASE_DIR / "resources" / "ippool"


def pytest_configure(config):
    import yaml
    from pathlib import Path
    suite_yaml = Path(__file__).parent / "suite.yaml"
    if suite_yaml.exists():
        new_res = yaml.safe_load(suite_yaml.read_text()).get("resources", {})
        _pri = {"required": 2, "optional": 1, "none": 0}
        existing = getattr(config, '_suite_resources', {})
        merged = dict(existing)
        for _k, _v in new_res.items():
            if _pri.get(_v, 0) > _pri.get(merged.get(_k, "none"), 0):
                merged[_k] = _v
        config._suite_resources = merged
    """Register custom pytest markers."""
    config.addinivalue_line(
        "markers", "timeout: mark test to run with a timeout"
    )


# ---------------------------------------------------------------------------
# Node-readiness gate — auto-skip PF/VF tests when nodes are not Ready
# ---------------------------------------------------------------------------
_readiness_cache = {}


def _is_node_ready(v1, node_name):
    """Check if a Kubernetes node has condition Ready=True."""
    try:
        node = v1.read_node(name=node_name)
        for cond in (node.status.conditions or []):
            if cond.type == "Ready":
                return cond.status == "True"
        return False
    except Exception:
        return False


def _check_nodes_ready(kind):
    """Check if PF or VF nodes are Ready. Cached per session."""
    if kind in _readiness_cache:
        return _readiness_cache[kind]

    try:
        k8_lib_init(os.path.join(Path.home(), ".kube", "config"))
        v1 = k8s_client.CoreV1Api()
        all_pods = []
        for ns in ("default", "kube-amd-network"):
            try:
                all_pods.extend(v1.list_namespaced_pod(ns).items)
            except Exception:
                pass
    except Exception:
        _readiness_cache[kind] = False
        return False

    if kind == "vf":
        target_pods = [p for p in all_pods if p.metadata.name.startswith("vf-")]
    else:
        target_pods = [p for p in all_pods if not p.metadata.name.startswith("vf-")]

    node_names = set()
    for pod in target_pods:
        node_name = getattr(pod.spec, "node_name", None) or getattr(pod.spec, "nodeName", None)
        if node_name:
            node_names.add(node_name)

    if not node_names:
        _readiness_cache[kind] = True
        return True

    for node_name in node_names:
        if not _is_node_ready(v1, node_name):
            _readiness_cache[kind] = False
            return False

    _readiness_cache[kind] = True
    return True


@pytest.fixture(autouse=True)
def skip_if_nodes_not_ready(request):
    """Auto-skip PF/VF tests when target workload nodes are not Ready."""
    base_name = request.node.name.split("[")[0]

    if base_name.endswith("_pf"):
        if not _check_nodes_ready("pf"):
            pytest.skip("PF workload node(s) not Ready")
    elif base_name.endswith("_vf"):
        if not _check_nodes_ready("vf"):
            pytest.skip("VF workload node(s) not Ready")


@pytest.fixture(scope="session")
def images(all_images):
    return all_images.get('network-operator', {})


@pytest.fixture(scope="module")
def amdgpu_deviceconfig_install(gpu_cluster, gpu_operator_install, all_images, environment):
    """Deploy amdgpu DeviceConfig before NetworkConfig creation.

    On OCP, both amdgpu (GPU operator) and ionic (network operator) build kernel
    modules via KMM and push them to the internal image registry. Creating the
    amdgpu DeviceConfig first:
      1. Proves the internal registry and KMM operator are healthy.
      2. Warms up the KMM build infrastructure so the subsequent ionic build
         (triggered by NetworkConfig) is faster and more reliable.

    Skipped when no GPU nodes are present in the cluster.
    """
    gpu_images = all_images.get('gpu-operator', {})

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    if ret_code != 0 or not gpu_nodes:
        LOG.info("No GPU nodes found — skipping amdgpu DeviceConfig creation")
        yield
        return

    # Cleanup stale DeviceConfigs left by a previous run
    devcfg_map = k8_util.k8_get_deviceconfigs_info(environment.gpu_operator_namespace)
    for devcfg_name in devcfg_map:
        k8_util.k8_delete_deviceconfig_cr(environment.gpu_operator_namespace, devcfg_name)
    if devcfg_map:
        time.sleep(10)

    test_config = {
        'metadata.namespace': environment.gpu_operator_namespace,
        'driver.enable': True,
        'driver.blacklist': True,
        'devicePlugin.enableNodeLabeller': True,
        'metricsExporter.enable': False,
        'testRunner.enable': False,
    }
    test_config.update(gpu_images)

    test_cfg_map = spec_util.build_deviceconfig_cr_template(
        test_config, gpu_nodes, 'device-plugin', environment.amdgpu_driver_spec)

    devicecfg_list = []
    for _spec_name, tcfg in test_cfg_map.items():
        cr_spec = spec_util.generate_k8_deviceconfig_cr(environment.gpu_operator_version, tcfg)
        ret_code, _out, ret_stderr = k8_util.k8_create_deviceconfig_cr(cr_spec)
        K8Helper.triage(environment, ret_code == 0,
                        f"Failed to create amdgpu DeviceConfig: {ret_stderr}")
        devicecfg_list.append(tcfg['metadata.name'])

    K8Helper.check_deviceconfig_status(environment, devicecfg_list)
    for devcfg in devicecfg_list:
        K8Helper.wait_kmm_worker_completion(environment, devcfg)

    yield

    devcfg_map = k8_util.k8_get_deviceconfigs_info(environment.gpu_operator_namespace)
    for devcfg_name in devcfg_map:
        k8_util.k8_delete_deviceconfig_cr(environment.gpu_operator_namespace, devcfg_name)


@pytest.fixture(scope="module")
def networkconfig_install(gpu_cluster, network_operator_install, amdgpu_deviceconfig_install, images, environment):
    """Create a NetworkConfig CR to trigger workload pod deployment.

    Follows the deviceconfig_install pattern: cleanup existing CRs, build
    config from images, create the CR, wait for DaemonSet rollout, then
    delete on teardown.

    Test modules that need a NetworkConfig should pull this in via a
    module-level autouse fixture so they can override it later for
    per-module customization.
    """
    nic_nodes = [n for n in gpu_cluster.cluster_nodes if n.is_nic_node()]
    if not nic_nodes:
        pytest.skip("No NIC nodes in cluster — skipping NetworkConfig creation")

    namespace = environment.network_operator_namespace
    nc_name = environment.networkconfig_name

    # Cleanup existing NetworkConfigs
    try:
        existing = list_networkconfigs_custom(namespace)
        for nc in existing:
            name = nc['metadata']['name']
            group, ver, plural = discover_networkconfig_crd()
            k8_util.k8_delete_custom_resource(group, ver, plural, namespace, name)
            LOG.info("Deleted existing NetworkConfig %s", name)
        if existing:
            time.sleep(10)
    except Exception as e:
        LOG.warning("Cleanup of existing NetworkConfigs failed: %s", e)

    test_config = {
        'metadata.namespace': namespace,
        'metadata.name': nc_name,
        'devicePlugin.enableNodeLabeller': True,
        'metricsExporter.enable': True,
    }
    test_config.update(images)

    # Configure ionic driver from spec if deployment mode is 'networkconfig'
    if hasattr(environment, 'ionic_driver_spec'):
        ionic_spec = environment.ionic_driver_spec
        deployment_mode = ionic_spec.get('driver-deployment', 'networkconfig')

        if deployment_mode == 'networkconfig':
            driver_version = ionic_spec.get('default-version')
            LOG.info("Configuring ionic driver in NetworkConfig: version=%s", driver_version)

            # Driver configuration - image comes from manifest, only set enable/version/blacklist
            test_config.update({
                'driver.enable': True,
                'driver.version': driver_version,
                'driver.blacklist': True,
            })
        else:
            LOG.info("Ionic driver deployment mode is '%s', driver section disabled in NetworkConfig",
                     deployment_mode)

    cr_spec = spec_util.generate_networkconfig_cr(test_config)
    ret_code, _, ret_stderr = k8_util.k8_create_custom_resource(cr_spec)
    K8Helper.triage(environment, ret_code == 0,
                    f"Failed to create NetworkConfig '{nc_name}': {ret_stderr}")

    # When driver mode is 'networkconfig', KMM must build the ionic driver image
    # before the network-operator creates DaemonSets.  k8_watch_daemon_set_rollout()
    # returns immediately when no DaemonSets exist yet, so we use the same
    # build-pod + kmm.ready-label check that the GPU operator uses.
    if (hasattr(environment, 'ionic_driver_spec') and
            deployment_mode == 'networkconfig'):
        LOG.info("Waiting for KMM to build ionic driver (build pod + kmm.ready label)...")
        nic_node_names = [n.node_name for n in nic_nodes]
        K8Helper.wait_kmm_module_ready(environment, namespace, nc_name, nic_node_names)

    K8Helper.watch_for_daemon_rollout(environment, namespace, len(nic_nodes))
    time.sleep(30)

    yield

    # Teardown — delete NetworkConfig
    try:
        group, ver, plural = discover_networkconfig_crd()
        k8_util.k8_delete_custom_resource(group, ver, plural, namespace, nc_name)
        LOG.info("Deleted NetworkConfig %s", nc_name)
    except Exception as e:
        LOG.warning("Failed to delete NetworkConfig %s: %s", nc_name, e)
