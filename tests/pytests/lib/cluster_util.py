#!/usr/bin/python3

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

import os
import json
import logging
from pathlib import Path

import lib.k8_util as k8_util
import lib.common as common
import lib.node_gpu_collector as node_gpu_collector

Logger = logging.getLogger("lib.cluster_util")


def detect_cluster_gpu_info(config) -> tuple:
    """Detect the GPU series and total GPU count in the cluster at collection time.

    Safe to call before any pytest fixture runs (e.g. from pytest_generate_tests).
    Extends detect_gpu_series() by also counting GPUs across all worker nodes —
    used to filter out requires-multi-gpu metrics on single-GPU testbeds.

    Returns all detected GPU series (heterogeneous cluster aware) and the total
    GPU count. If any node probe fails, num_gpus is returned as None to disable
    topology-based filtering (conservative: better to generate extra test cases
    than to silently drop requires-multi-gpu cases on a failed node).

    Results are cached on the pytest config object under '_cluster_gpu_info' so
    repeated calls from pytest_generate_tests (one per test function) only run
    discovery once.

    Args:
        config: pytest config object available in pytest_generate_tests.

    Returns:
        (all_series, num_gpus) where all_series is a list of GPU series strings
        found across all nodes (may be empty), and num_gpus is the total GPU
        count across all nodes, or None if any node probe was incomplete.
    """
    # Return cached result to avoid repeated debug-pod discovery per test function
    _CACHE_KEY = '_cluster_gpu_info'
    if hasattr(config, _CACHE_KEY):
        return getattr(config, _CACHE_KEY)

    # 1. Kubeconfig
    kube_config = os.path.join(Path.home(), ".kube", "config")
    if not os.path.exists(kube_config):
        Logger.warning("detect_cluster_gpu_info: ~/.kube/config not found")
        result = [], 0
        setattr(config, _CACHE_KEY, result)
        return result
    try:
        k8_util.k8_lib_init(kube_config)
    except Exception as e:
        Logger.warning(f"detect_cluster_gpu_info: k8_lib_init failed: {e}")
        result = [], 0
        setattr(config, _CACHE_KEY, result)
        return result

    # 2. Pull secrets
    secrets_file = os.path.join(Path.home(), ".kube", "secrets.json")
    secrets_opt = config.getoption("--secrets-json", default=None)
    if secrets_opt:
        secrets_file = secrets_opt
    k8_secrets = None
    if os.path.exists(secrets_file):
        with open(secrets_file) as f:
            k8_secrets = json.load(f)
    else:
        Logger.warning(f"detect_cluster_gpu_info: secrets file not found at {secrets_file}")

    # 3. Registry
    registry = "docker.io"
    image_manifest = config.getoption("--image-manifest", default=None)
    if image_manifest and os.path.exists(image_manifest):
        try:
            import ruamel.yaml
            yaml = ruamel.yaml.YAML()
            with open(image_manifest) as f:
                image_data = yaml.load(f)
            # Registry path mirrors conftest.py all_images fixture (images.meta.registry)
            image_meta = image_data.get("images", {}).get("meta", {})
            reg = image_meta.get("registry", {})
            mirror = reg.get("mirror", {})
            if mirror.get("enable") == "yes":
                registry = mirror["url"]
            else:
                registry = reg.get("default", "docker.io")
        except Exception as e:
            Logger.warning(f"detect_cluster_gpu_info: could not parse image manifest: {e}")

    # 4. Build minimal k8_cluster stub and initialise pull secrets
    stub = common.k8_cluster.BuildK8Cluster([])
    stub.k8_registry = registry
    if k8_secrets:
        stub.k8_secrets = k8_secrets
        if not k8_util.k8_init_cluster(stub, ["default"]):
            Logger.warning("detect_cluster_gpu_info: k8_init_cluster failed (transient API error) — "
                           "debug pod may still work if secrets already exist")

    # 5. Discover GPU series and count across all worker nodes.
    # Track probe success per node: a failed probe (empty GPU list due to debug pod error)
    # is distinct from a node with no AMD GPUs. If any probe fails we cannot reliably
    # determine the total GPU count, so return None for num_gpus to disable topology
    # filtering (conservative — better to generate extra cases than drop valid ones).
    ret_code, k8_nodes = k8_util.k8_get_nodes()
    if ret_code != 0 or not k8_nodes:
        Logger.warning("detect_cluster_gpu_info: failed to list cluster nodes")
        result = [], 0
        setattr(config, _CACHE_KEY, result)
        return result

    all_series = []   # ordered, deduplicated list of detected GPU series
    total_gpus = 0
    any_probe_failed = False

    for node in k8_nodes:
        node_name = node.get("metadata", {}).get("name")
        if not node_name:
            continue
        hw_info = node_gpu_collector.collect_gpu_hardware_info_by_lspci(stub, node_name)
        gpus = hw_info.get("gpus", [])
        probe_ok = hw_info.get("probe_success", True)  # treat absent key as success
        if not probe_ok:
            Logger.warning(f"detect_cluster_gpu_info: probe failed on {node_name} — "
                           "disabling topology filter")
            any_probe_failed = True
        for gpu in gpus:
            series = gpu.get("gpu_series")
            if series:
                if series not in all_series:
                    all_series.append(series)
                    Logger.info(f"detect_cluster_gpu_info: detected {series} on node {node_name}")
                total_gpus += 1

    # Return None for num_gpus when any probe failed — caller disables topology filter
    effective_num_gpus = None if any_probe_failed else total_gpus

    if not all_series:
        Logger.warning("detect_cluster_gpu_info: no AMD GPU found on any cluster node")
    else:
        Logger.info(f"detect_cluster_gpu_info: series={all_series}, total_gpus={total_gpus}"
                    + (" (topology filter DISABLED — probe failed on ≥1 node)" if any_probe_failed else ""))

    result = all_series, effective_num_gpus
    setattr(config, _CACHE_KEY, result)
    return result


def detect_gpu_series(config) -> str:
    """Detect the GPU series present in the cluster at collection time.

    Thin wrapper around detect_cluster_gpu_info() for backward compatibility.
    Returns the first detected series, or None if undetectable.

    Args:
        config: pytest config object available in pytest_generate_tests.

    Returns:
        GPU series string (e.g. 'MI325X'), or None if undetectable.
    """
    all_series, _ = detect_cluster_gpu_info(config)
    return all_series[0] if all_series else None

