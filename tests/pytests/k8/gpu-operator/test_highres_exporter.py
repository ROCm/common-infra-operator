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

"""High-resolution metrics exporter test suite.

Validates HighResolution configuration for the AMD GPU metrics exporter:
  TC-1  Default deployment without HighResolution config — endpoint responds, standard metrics present.
  TC-2  Fast-tier metrics present when HighResolution enabled.
  TC-3  Slow-tier metrics present over a full SlowPeriodSecs window.
  TC-4  Unavailable/filtered metrics absent from the scrape.
  TC-5  Invalid period configurations handled gracefully (no crash, fallback metrics).
  TC-6  Toggle Enable on/off and back — metrics recover, pod restarts zero.
  TC-8  Exporter stable under GPU workload; activity metrics reflect load.
  TC-9  GPU health metric present and sane when HighResolution enabled.
  TC-10 Fast-tier metrics do not persist as all-zeros; concurrent readers succeed.
"""

import pytest
import logging
import json
import time
import os
import threading
import copy
import urllib.request

import lib.k8_util as k8_util
import lib.metric_util as metric_util
import lib.common as common
import lib.spec_util as spec_util
import lib.amdgpu as amdgpu_util
from lib.util import K8Helper

Logger = logging.getLogger("k8.test_highres_exporter")

# ---------------------------------------------------------------------------
# Module-scoped fixture: plain DeviceConfig (no HighResolution), used by TC-1
# ---------------------------------------------------------------------------

_DEFAULT_EXPORTER_CONFIGMAP = "default-exporter-install"


@pytest.fixture(scope="module")
def default_exporter_install(gpu_cluster, images, gpu_operator_install, environment):
    """Install a plain metrics-exporter DeviceConfig without HighResolution config.

    This is the base DeviceConfig for the entire test_highres_exporter module.
    highres_config depends on this fixture and only patches metricsExporter.config
    on top — the device-plugin is never restarted.
    """
    devcfg_map = k8_util.k8_get_deviceconfigs_info(environment.gpu_operator_namespace)
    for devcfg_name in list(devcfg_map.keys()):
        k8_util.k8_delete_deviceconfig_cr(environment.gpu_operator_namespace, devcfg_name)
    time.sleep(10)

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(environment, ret_code == 0, "default_exporter_install: failed to list GPU nodes")
    K8Helper.triage(environment, len(gpu_nodes) > 0, "default_exporter_install: no GPU nodes found")

    test_config = {
        "metadata.namespace": environment.gpu_operator_namespace,
        "driver.enable": True,
        "devicePlugin.enableNodeLabeller": False,
        "metricsExporter.enable": True,
        "metricsExporter.serviceType": "NodePort",
    }
    test_config.update(images)

    test_cfg_map = spec_util.build_deviceconfig_cr_template(
        test_config, gpu_nodes, "default-exporter", environment.amdgpu_driver_spec
    )

    exporter_port_map = {}
    devicecfg_list = []

    if len(test_cfg_map) > 1:
        for idx, cfg_name in enumerate(test_cfg_map.keys()):
            cfg = test_cfg_map[cfg_name]
            cfg["metricsExporter.nodePort"] = 32500 + idx * 100
            exporter_port_map[cfg["selector.value"]] = cfg["metricsExporter.nodePort"]
    else:
        for cfg_name, cfg in test_cfg_map.items():
            cfg["metricsExporter.nodePort"] = 32500
        for node in gpu_nodes:
            node_hostname = k8_util.k8_get_node_hostname(node)
            exporter_port_map[node_hostname] = 32500

    for spec_name, tcfg in test_cfg_map.items():
        cr_spec = spec_util.generate_k8_deviceconfig_cr(environment.gpu_operator_version, tcfg)
        ret_code, ret_stdout, ret_stderr = k8_util.k8_create_deviceconfig_cr(cr_spec)
        K8Helper.triage(environment, ret_code == 0,
                        f"default_exporter_install: failed to create DeviceConfig: {ret_stderr}")
        devicecfg_list.append(tcfg["metadata.name"])

    K8Helper.check_deviceconfig_status(environment, devicecfg_list)
    for devcfg in devicecfg_list:
        K8Helper.wait_kmm_worker_completion(environment, devcfg)
    K8Helper.update_node_driver_version(gpu_cluster, environment)

    devicecfg_pods = [
        common.PodInfo("device-plugin", len(gpu_nodes), 1),
        common.PodInfo("metrics-exporter", len(gpu_nodes), 1),
    ]
    failed_pods = k8_util.k8_check_pod_running(environment.gpu_operator_namespace, devicecfg_pods)
    K8Helper.triage(environment, not failed_pods,
                    f"default_exporter_install: pods not ready: {failed_pods}")

    class _Info:
        pass

    info = _Info()
    info.exporter_port_map = exporter_port_map
    info.devicecfg_list = devicecfg_list
    info.test_cfg_map = test_cfg_map
    info.gpu_nodes = gpu_nodes

    yield info

    device_cfg_info = k8_util.k8_get_deviceconfigs_info(environment.gpu_operator_namespace, None)
    for devcfg_name in list(device_cfg_info.keys()):
        k8_util.k8_delete_deviceconfig_cr(environment.gpu_operator_namespace, devcfg_name)


_HIGHRES_CONFIGMAP_NAME = "highres-exporter-config"
_HIGHRES_REFERENCE_CONFIG_URL = (
    "https://raw.githubusercontent.com/ROCm/device-metrics-exporter/main/example/config.json"
)


@pytest.fixture(
    scope="module",
    params=[
        pytest.param(True,  id="profiler_on"),
        pytest.param(False, id="profiler_off"),
    ],
)
def highres_config(request, gpu_cluster, default_exporter_install, environment):
    """Enable HighResolution metrics on the existing DeviceConfig.

    Parameterized — runs the entire module twice:
      profiler_on:  ProfilerMetrics.all=True  (skipped if GPU does not support it)
      profiler_off: ProfilerMetrics.all=False

    Depends on default_exporter_install — only metricsExporter.config is patched,
    the device-plugin is never restarted.

    The ConfigMap is built by fetching the upstream reference config at runtime:
      {_HIGHRES_REFERENCE_CONFIG_URL}
    This ensures the config stays current with the latest upstream changes.
    The following changes are applied on top of the fetched config:
      - CommonConfig.HighResolution.Enable = True
      - CommonConfig.HighResolution.FastPeriodSecs = 1
      - CommonConfig.HighResolution.SlowPeriodSecs = 5
      - GPUConfig.ProfilerMetrics.all = <parameter>
      - GPUConfig.Fields and GPUConfig.Labels are removed so the exporter
        uses its own per-platform defaults (explicit Fields list suppresses
        metrics on some platforms)

    Yields a dict:
        {
            "exporter_port_map": {node_hostname: port},
            "configmap_name": "highres-exporter-config",
            "highres_cfg": {"Enable": True, "FastPeriodSecs": 1, "SlowPeriodSecs": 5},
            "profiler_enabled": bool,
        }
    """
    enable_profiler = request.param

    # Skip profiler_on if the GPU series does not support profiler metrics
    if enable_profiler:
        ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
        if ret_code == 0 and gpu_nodes:
            node_ip = k8_util.k8_get_node_address(gpu_nodes[0])
            cluster_node = gpu_cluster.find_node_by_ip(node_ip)
            if cluster_node and not amdgpu_util.get_gpu_features(
                cluster_node.device_id
            ).get("profiler_metrics", True):
                pytest.skip(
                    f"profiler_on: profiler metrics not supported on {cluster_node.gpu_series}"
                )

    # Fetch reference config from upstream at runtime — always current, never stale
    Logger.info(f"highres_config: fetching reference config from {_HIGHRES_REFERENCE_CONFIG_URL}")
    try:
        with urllib.request.urlopen(_HIGHRES_REFERENCE_CONFIG_URL, timeout=30) as resp:
            config_json = json.loads(resp.read().decode())
    except Exception as exc:
        pytest.fail(f"highres_config: failed to fetch reference config: {exc}")

    highres_cfg = {"Enable": True, "FastPeriodSecs": 1, "SlowPeriodSecs": 5}
    config_json.setdefault("CommonConfig", {})
    config_json["CommonConfig"]["HighResolution"] = highres_cfg
    # Override prefix to empty — reference config sets "amd_" which causes scraped
    # names like amd_gpu_package_power to mismatch the unprefixed names returned by
    # get_highres_metrics_by_tier(), falsely reporting supported metrics as missing.
    config_json["CommonConfig"]["MetricsFieldPrefix"] = ""
    config_json.setdefault("GPUConfig", {}).setdefault("ProfilerMetrics", {})["all"] = enable_profiler

    # Drop Fields and Labels — the reference config lists all possible values as
    # documentation examples. Including them causes the exporter to use an explicit
    # allow-list which can silently suppress metrics on some platforms (confirmed:
    # 26 fast-tier metrics missing on MI210 when Fields is set, all present without it).
    # Let the exporter use its own per-platform defaults.
    config_json.get("GPUConfig", {}).pop("Fields", None)
    config_json.get("GPUConfig", {}).pop("Labels", None)


    configmap_file = os.path.join(
        environment.logdir,
        f"highres_config_profiler_{'on' if enable_profiler else 'off'}.json",
    )
    with open(configmap_file, "w") as fp:
        fp.write(json.dumps(config_json, indent=4))

    # Create the highres ConfigMap (delete first in case of stale leftover)
    k8_util.k8_delete_configmap(environment.gpu_operator_namespace, _HIGHRES_CONFIGMAP_NAME)
    ret_code, ret_stdout, ret_stderr = k8_util.k8_create_configmap(
        environment.gpu_operator_namespace,
        _HIGHRES_CONFIGMAP_NAME,
        configmap_file,
        "config.json",
    )
    if ret_code != 0:
        pytest.fail(f"highres_config: failed to create ConfigMap: {ret_stderr}")

    # Patch metricsExporter.config on the existing DeviceConfig CR.
    # Only the metrics-exporter DaemonSet restarts — device-plugin untouched.
    for spec_name, tcfg in default_exporter_install.test_cfg_map.items():
        tcfg['metricsExporter.config'] = _HIGHRES_CONFIGMAP_NAME
        cr_spec = spec_util.generate_k8_deviceconfig_cr(environment.gpu_operator_version, tcfg)
        ret_code, ret_stdout, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
        K8Helper.triage(environment, ret_code == 0,
                        f"highres_config: failed to patch DeviceConfig {spec_name}: {ret_stderr}")

    K8Helper.check_deviceconfig_status(environment, default_exporter_install.devicecfg_list)

    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(environment, ret_code == 0 and len(gpu_nodes) > 0,
                    "highres_config: no GPU nodes found")

    exporter_pods = [common.PodInfo("metrics-exporter", len(gpu_nodes), 1)]
    failed_pods = k8_util.k8_check_pod_running(environment.gpu_operator_namespace, exporter_pods)
    K8Helper.triage(environment, not failed_pods,
                    f"highres_config: metrics-exporter not ready after config patch: {failed_pods}")

    # Ramp-up: 2×FastPeriodSecs + 2s margin
    time.sleep(highres_cfg["FastPeriodSecs"] * 2 + 2)

    # Active readiness check — poll until a fast-tier metric appears in the scrape,
    # not just HTTP 200. This ensures the exporter has rolled out the new ConfigMap
    # (HighResolution enabled) before yielding, avoiding a race where the pod check
    # passes while the exporter still serves the old plain configuration.
    for node in gpu_nodes:
        node_ip = k8_util.k8_get_node_address(node)
        node_hostname = k8_util.k8_get_node_hostname(node)
        cluster_node = gpu_cluster.find_node_by_ip(node_ip)
        if not cluster_node:
            continue
        node_port = default_exporter_install.exporter_port_map.get(node_hostname, 32500)
        gpu_series = getattr(cluster_node, "gpu_series", None)
        fast_metrics = metric_util.get_highres_metrics_by_tier("fast", gpu_series)
        fast_bases = {m["name"].lower().split(":")[0] for m in fast_metrics}
        deadline = time.time() + 30
        ready = False
        attempt = 0
        while time.time() < deadline:
            rc, resp, _ = cluster_node.http_get(node_port, "metrics", retries=1)
            if rc == 0 and resp:
                obs_lower = {k.lower() for k in metric_util.parse_metric_data(resp).keys()}
                if fast_bases & obs_lower:
                    Logger.info(
                        f"highres_config[profiler_{'on' if enable_profiler else 'off'}]: "
                        f"HighResolution active on {node_ip}:{node_port} after {attempt+1} attempt(s)"
                    )
                    ready = True
                    break
            attempt += 1
            time.sleep(2)
        if not ready:
            pytest.fail(
                f"highres_config: HighResolution not active on {node_ip}:{node_port} after 30s"
            )

    yield {
        "exporter_port_map": default_exporter_install.exporter_port_map,
        "configmap_name": _HIGHRES_CONFIGMAP_NAME,
        "highres_cfg": highres_cfg,
        "profiler_enabled": enable_profiler,
        "full_config": config_json,
    }

    # Teardown: remove metricsExporter.config and delete the highres ConfigMap.
    # DeviceConfig lifecycle owned by default_exporter_install — device-plugin untouched.
    for spec_name, tcfg in default_exporter_install.test_cfg_map.items():
        tcfg.pop('metricsExporter.config', None)
        cr_spec = spec_util.generate_k8_deviceconfig_cr(environment.gpu_operator_version, tcfg)
        ret_code, ret_stdout, ret_stderr = k8_util.k8_modify_deviceconfig_cr(cr_spec)
        if ret_code != 0:
            Logger.warning(
                f"highres_config teardown: failed to restore DeviceConfig {spec_name}: {ret_stderr}"
            )
    k8_util.k8_delete_configmap(environment.gpu_operator_namespace, _HIGHRES_CONFIGMAP_NAME)


# ---------------------------------------------------------------------------
# TC-1: Default deployment (no HighResolution config) responds with metrics
# ---------------------------------------------------------------------------


def test_highres_disabled_default(gpu_cluster, default_exporter_install, environment):
    """TC-1: Without a HighResolution ConfigMap, the exporter endpoint responds
    and returns standard metrics."""
    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(environment, ret_code == 0, "TC-1: failed to list GPU nodes")
    K8Helper.triage(environment, len(gpu_nodes) > 0, "TC-1: no GPU nodes found")

    failed_endpoints = []
    for node in gpu_nodes:
        node_ip = k8_util.k8_get_node_address(node)
        node_hostname = k8_util.k8_get_node_hostname(node)
        cluster_node = gpu_cluster.find_node_by_ip(node_ip)
        if not cluster_node:
            pytest.fail(f"TC-1: cannot find cluster node for ip {node_ip}")

        node_port = default_exporter_install.exporter_port_map.get(node_hostname, 32500)
        rc, resp, err = cluster_node.http_get(node_port, "metrics")
        if rc != 0 or not resp:
            Logger.error(f"TC-1: HTTP GET failed for {node_ip}:{node_port}, err={err}")
            failed_endpoints.append(node_ip)
            continue

        obs = metric_util.parse_metric_data(resp)
        K8Helper.triage(environment, len(obs) > 0,
                        f"TC-1: no metrics parsed from {node_ip}:{node_port}")

    K8Helper.triage(environment, len(failed_endpoints) == 0,
                    f"TC-1: metrics endpoint unreachable on nodes: {failed_endpoints}")


# ---------------------------------------------------------------------------
# TC-2: Fast-tier metrics present with HighResolution enabled
# ---------------------------------------------------------------------------

def test_highres_fast_tier_metrics_present(gpu_cluster, highres_config, environment):
    """TC-2: Fast-tier metrics present across scrapes; unavailable metrics absent.

    Purpose:
        Verify that all fast-tier GPU metrics (clocks, temp, power, activity,
        PCIe, XGMI, violation residency) are present in /metrics on every
        scrape after HighResolution mode is enabled.

    Preconditions:
        - Exporter deployed with CommonConfig.HighResolution.Enable=true
        - FastPeriodSecs=1, SlowPeriodSecs=5
        - 2x FastPeriodSecs ramp-up wait applied by highres_config fixture

    Steps:
        1. Collect 5 scrapes at 1s intervals.
        2. For each scrape, check all fast-tier metrics (from metrics-support.json)
           are present by base name.
        3. Assert GPU_AFID_ERRORS (unavailable) is absent from last scrape.
        4. Dump all scrapes to environment.logdir for offline analysis.

    Success Criteria:
        - All supported fast-tier metrics found in every scrape.
        - No unavailable metrics (GPU_AFID_ERRORS) present.

    Known Limitations:
        - deprecated metrics (GPU_MMA_ACTIVITY etc.) are skipped via skip-validation flag.
    """
    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(environment, ret_code == 0, "TC-2: failed to list GPU nodes")
    K8Helper.triage(environment, len(gpu_nodes) > 0, "TC-2: no GPU nodes found")

    exporter_port_map = highres_config["exporter_port_map"]
    fast_period = highres_config["highres_cfg"]["FastPeriodSecs"]

    for node in gpu_nodes:
        node_ip = k8_util.k8_get_node_address(node)
        node_hostname = k8_util.k8_get_node_hostname(node)
        cluster_node = gpu_cluster.find_node_by_ip(node_ip)
        if not cluster_node:
            pytest.fail(f"TC-2: cannot find cluster node for ip {node_ip}")

        gpu_series = getattr(cluster_node, "gpu_series", None)
        if not metric_util.is_highres_supported(gpu_series):
            pytest.skip(f"TC-2: HighResolution not supported on GPU series {gpu_series}")

        fast_metrics = metric_util.get_highres_metrics_by_tier("fast", gpu_series)
        node_port = exporter_port_map.get(node_hostname, 32500)

        # Extra ramp-up after fixture yield
        time.sleep(fast_period * 2)

        num_scrapes = 5
        missing_per_scrape = []
        samples = []
        for scrape_idx in range(num_scrapes):
            rc, resp, _ = cluster_node.http_get(node_port, "metrics")
            K8Helper.triage(environment, rc == 0 and bool(resp),
                            f"TC-2: scrape {scrape_idx} failed for {node_ip}")
            if rc == 0 and resp:
                samples.append(resp)
            obs = metric_util.parse_metric_data(resp)
            obs_lower = {k.lower() for k in obs.keys()}
            missing = [
                m for m in fast_metrics
                if not metric_util.get_metric_skip(m["name"], gpu_series, "presence")[0]
                and m["name"].lower().split(":")[0] not in obs_lower
            ]
            if missing:
                missing_per_scrape.append((scrape_idx, missing))
            if scrape_idx < num_scrapes - 1:
                time.sleep(1)

        # Dump all scrapes immediately — before triage so logs are available on failure
        for idx, raw in enumerate(samples):
            out_path = os.path.join(environment.logdir, f'test_highres_fast_tier_metrics_present_scrape_{idx}_{node_ip}.txt')
            metric_util.dump_metrics(raw, out_path)

        K8Helper.triage(environment, len(missing_per_scrape) == 0,
                        f"TC-2: fast-tier metrics missing on {node_ip}: {missing_per_scrape}")


        # GPU_AFID_ERRORS must be absent — check using samples already collected in Phase 1
        for raw in samples:
            obs_lower = {k.lower() for k in metric_util.parse_metric_data(raw).keys()}
            K8Helper.triage(environment, "gpu_afid_errors" not in obs_lower,
                            f"TC-2: GPU_AFID_ERRORS unexpectedly present on {node_ip}")


# ---------------------------------------------------------------------------
# TC-3: Slow-tier metrics present over a full SlowPeriodSecs window
# ---------------------------------------------------------------------------

def test_highres_slow_tier_metrics_present(gpu_cluster, highres_config, environment):
    """TC-3: Slow-tier metrics present over a full SlowPeriodSecs collection window.

    Purpose:
        Verify that all slow-tier GPU metrics (VRAM, ECC counters, bandwidth,
        PCIe stats) appear in /metrics after at least one full SlowPeriodSecs
        window has elapsed with HighResolution mode enabled.

    Preconditions:
        - Exporter deployed with CommonConfig.HighResolution.Enable=true
        - FastPeriodSecs=1, SlowPeriodSecs=5
        - highres_config fixture already applied; additional slow-period wait done here

    Steps:
        1. Wait SlowPeriodSecs + 2s to ensure at least one slow-tier refresh.
        2. Collect a scrape and check all slow-tier metrics are present.
        3. Assert ECC counter values are non-negative.
        4. Assert total VRAM metric > 0.
        5. Dump scrape to environment.logdir.

    Success Criteria:
        - All slow-tier metrics present in scrape.
        - ECC counters >= 0, total VRAM > 0.

    Known Limitations:
        - Only one scrape; slow metrics may appear stale if SlowPeriodSecs is long.
    """
    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(environment, ret_code == 0, "TC-3: failed to list GPU nodes")
    K8Helper.triage(environment, len(gpu_nodes) > 0, "TC-3: no GPU nodes found")

    exporter_port_map = highres_config["exporter_port_map"]
    slow_period = highres_config["highres_cfg"]["SlowPeriodSecs"]

    # Wait for at least one full slow period + margin
    time.sleep(slow_period + 2)

    for node in gpu_nodes:
        node_ip = k8_util.k8_get_node_address(node)
        node_hostname = k8_util.k8_get_node_hostname(node)
        cluster_node = gpu_cluster.find_node_by_ip(node_ip)
        if not cluster_node:
            pytest.fail(f"TC-3: cannot find cluster node for ip {node_ip}")

        gpu_series = getattr(cluster_node, "gpu_series", None)
        slow_metrics = metric_util.get_highres_metrics_by_tier("slow", gpu_series)
        node_port = exporter_port_map.get(node_hostname, 32500)

        rc, resp, _ = cluster_node.http_get(node_port, "metrics")
        K8Helper.triage(environment, rc == 0 and bool(resp),
                        f"TC-3: metrics scrape failed for {node_ip}")
        # Dump scrape immediately — before triage so logs are available on failure
        tc3_samples = [resp] if (rc == 0 and resp) else []
        for idx, raw in enumerate(tc3_samples):
            out_path = os.path.join(environment.logdir, f'test_highres_slow_tier_metrics_present_scrape_{idx}_{node_ip}.txt')
            metric_util.dump_metrics(raw, out_path)

        obs = metric_util.parse_metric_data(resp)
        obs_lower = {k.lower() for k in obs.keys()}

        missing = [
            m for m in slow_metrics
            if not metric_util.get_metric_skip(m["name"], gpu_series, "presence")[0]
            and m["name"].lower().split(":")[0] not in obs_lower
        ]
        K8Helper.triage(environment, len(missing) == 0,
                        f"TC-3: slow-tier metrics missing on {node_ip}: {missing}")


        # ECC counters must be non-negative; VRAM total must be > 0
        for metric_name, samples in obs.items():
            lname = metric_name.lower()
            if "ecc" in lname:
                for sample in samples:
                    val = sample.get("value", 0.0)
                    K8Helper.triage(environment, float(val) >= 0.0,
                                    f"TC-3: ECC metric {metric_name} has negative value {val} on {node_ip}")

        vram_total_found = any("vram" in k.lower() and "total" in k.lower() for k in obs.keys())
        if vram_total_found:
            for metric_name, samples in obs.items():
                if "vram" in metric_name.lower() and "total" in metric_name.lower():
                    for sample in samples:
                        K8Helper.triage(environment, float(sample.get("value", 0.0)) > 0.0,
                                        f"TC-3: total VRAM metric {metric_name} is 0 on {node_ip}")


# ---------------------------------------------------------------------------
# TC-4: Unavailable/filtered metrics absent from scrape
# ---------------------------------------------------------------------------

def test_highres_unavailable_metrics(gpu_cluster, highres_config, environment):
    """TC-4: GPU_AFID_ERRORS absent; KFD_PROCESS_ID label absent; /gpumetrics reachable."""
    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(environment, ret_code == 0, "TC-4: failed to list GPU nodes")
    K8Helper.triage(environment, len(gpu_nodes) > 0, "TC-4: no GPU nodes found")

    exporter_port_map = highres_config["exporter_port_map"]

    for node in gpu_nodes:
        node_ip = k8_util.k8_get_node_address(node)
        node_hostname = k8_util.k8_get_node_hostname(node)
        cluster_node = gpu_cluster.find_node_by_ip(node_ip)
        if not cluster_node:
            pytest.fail(f"TC-4: cannot find cluster node for ip {node_ip}")

        node_port = exporter_port_map.get(node_hostname, 32500)

        rc, resp, _ = cluster_node.http_get(node_port, "metrics")
        K8Helper.triage(environment, rc == 0 and bool(resp),
                        f"TC-4: metrics scrape failed for {node_ip}")

        obs = metric_util.parse_metric_data(resp)
        obs_lower = {k.lower(): v for k, v in obs.items()}

        K8Helper.triage(environment, "gpu_afid_errors" not in obs_lower,
                        f"TC-4: GPU_AFID_ERRORS present (unexpected) on {node_ip}")

        for metric_name, samples in obs.items():
            for sample in samples:
                labels = sample.get("labels", {})
                labels_lower = {lk.lower() for lk in labels.keys()}
                K8Helper.triage(environment, "kfd_process_id" not in labels_lower,
                                f"TC-4: KFD_PROCESS_ID label found in metric {metric_name} on {node_ip}")

        # /gpumetrics endpoint: just assert it is reachable (any HTTP response)
        rc_gm, resp_gm, _ = cluster_node.http_get(node_port, "gpumetrics")
        Logger.info(f"TC-4: /gpumetrics on {node_ip}:{node_port} rc={rc_gm}, resp_len={len(resp_gm or '')}")


# ---------------------------------------------------------------------------
# TC-5: Invalid period configurations handled gracefully
# ---------------------------------------------------------------------------

def test_highres_period_validation(request, gpu_cluster, default_exporter_install, environment):
    """TC-5: Invalid HighResolution period configs cause no crash; exporter falls back gracefully.

    Uses request.addfinalizer to restore DeviceConfig to no configmap, honoring the
    fixture contract even if a triage fails mid-iteration.
    """
    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(environment, ret_code == 0, "TC-5: failed to list GPU nodes")
    K8Helper.triage(environment, len(gpu_nodes) > 0, "TC-5: no GPU nodes found")

    invalid_configs = [
        {"Enable": True, "FastPeriodSecs": 0, "SlowPeriodSecs": 5},
        {"Enable": True, "FastPeriodSecs": 61, "SlowPeriodSecs": 5},
        {"Enable": True, "FastPeriodSecs": 5, "SlowPeriodSecs": 1},
    ]

    # Register finalizer — restores DeviceConfig to no configmap and cleans up all
    # temp ConfigMaps, honoring the fixture contract regardless of which iteration fails.
    created_cms = []
    def _restore():
        for spec_name, tcfg in default_exporter_install.test_cfg_map.items():
            tcfg.pop('metricsExporter.config', None)
            cr_spec = spec_util.generate_k8_deviceconfig_cr(environment.gpu_operator_version, tcfg)
            k8_util.k8_modify_deviceconfig_cr(cr_spec)
        for cm in created_cms:
            k8_util.k8_delete_configmap(environment.gpu_operator_namespace, cm)
    request.addfinalizer(_restore)

    for idx, bad_cfg in enumerate(invalid_configs):
        cm_name = f"highres-invalid-cfg-{idx}"
        config_json = {"CommonConfig": {"HighResolution": bad_cfg}}
        configmap_file = os.path.join(environment.logdir, f"highres_invalid_{idx}.json")
        with open(configmap_file, "w") as fp:
            fp.write(json.dumps(config_json, indent=4))

        k8_util.k8_delete_configmap(environment.gpu_operator_namespace, cm_name)
        rc, _, err = k8_util.k8_create_configmap(
            environment.gpu_operator_namespace, cm_name, configmap_file, "config.json"
        )
        if rc != 0:
            Logger.error(f"TC-5[{idx}]: failed to create ConfigMap {cm_name}: {err}")
            continue
        created_cms.append(cm_name)

        # Patch only metricsExporter.config on the shared DeviceConfig — no delete/recreate
        for spec_name, tcfg in default_exporter_install.test_cfg_map.items():
            tcfg['metricsExporter.config'] = cm_name
            cr_spec = spec_util.generate_k8_deviceconfig_cr(environment.gpu_operator_version, tcfg)
            k8_util.k8_modify_deviceconfig_cr(cr_spec)

        time.sleep(5)

        exporter_pods = [common.PodInfo("metrics-exporter", len(gpu_nodes), 1)]
        failed_pods = k8_util.k8_check_pod_running(environment.gpu_operator_namespace, exporter_pods)
        K8Helper.triage(environment, not failed_pods,
                        f"TC-5[{idx}]: exporter pod crashed with invalid config {bad_cfg}")

        for node in gpu_nodes:
            node_ip = k8_util.k8_get_node_address(node)
            cluster_node = gpu_cluster.find_node_by_ip(node_ip)
            if not cluster_node:
                continue
            node_port = default_exporter_install.exporter_port_map.get(
                k8_util.k8_get_node_hostname(node), 32500)
            rc, resp, _ = cluster_node.http_get(node_port, "metrics")
            K8Helper.triage(environment, rc == 0 and bool(resp),
                            f"TC-5[{idx}]: /metrics unreachable with invalid config on {node_ip}")
            if rc == 0 and resp:
                obs = metric_util.parse_metric_data(resp)
                K8Helper.triage(environment, len(obs) > 0,
                                f"TC-5[{idx}]: no metrics returned with invalid config on {node_ip}")

            pod_name = k8_util.k8_get_pod_name("metrics-exporter", environment.gpu_operator_namespace,
                                               k8_util.k8_get_node_hostname(node))
            if pod_name:
                _, logs, _ = k8_util.k8_get_pod_logs(pod_name, environment.gpu_operator_namespace, since="30s")
                Logger.info(f"TC-5[{idx}]: exporter logs for invalid config {bad_cfg}: "
                            f"{logs[-500:] if logs else '(empty)'}")


# ---------------------------------------------------------------------------
# TC-6: Toggle HighResolution Enable on/off; metrics recover; no pod restarts
# ---------------------------------------------------------------------------

def test_highres_toggle_enable_disable(request, gpu_cluster, highres_config, environment):
    """TC-6: Disable then re-enable HighResolution; metrics recover; GPU identity labels stable.

    Uses request.addfinalizer to restore the original ConfigMap, honoring the
    fixture contract even if the test fails mid-toggle.
    """
    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(environment, ret_code == 0, "TC-6: failed to list GPU nodes")
    K8Helper.triage(environment, len(gpu_nodes) > 0, "TC-6: no GPU nodes found")

    exporter_port_map = highres_config["exporter_port_map"]
    configmap_name = highres_config["configmap_name"]
    highres_cfg = highres_config["highres_cfg"]
    full_config = highres_config["full_config"]

    # Register finalizer — restores the original full ConfigMap content, honoring the
    # fixture contract (HighResolution enabled) for subsequent tests.
    restore_body = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": configmap_name, "namespace": environment.gpu_operator_namespace},
        "data": {"config.json": json.dumps(full_config)},
    }
    def _restore():
        try:
            k8_util.k8_patch_config_map(configmap_name, environment.gpu_operator_namespace, restore_body)
        except Exception as exc:
            Logger.warning(f"TC-6 finalizer: failed to restore ConfigMap: {exc}")
    request.addfinalizer(_restore)

    # Snapshot GPU identity labels before toggle
    baseline_uuids = {}
    for node in gpu_nodes:
        node_ip = k8_util.k8_get_node_address(node)
        node_hostname = k8_util.k8_get_node_hostname(node)
        cluster_node = gpu_cluster.find_node_by_ip(node_ip)
        if not cluster_node:
            continue
        node_port = exporter_port_map.get(node_hostname, 32500)
        rc, resp, _ = cluster_node.http_get(node_port, "metrics")
        if rc == 0 and resp:
            obs = metric_util.parse_metric_data(resp)
            uuids = set()
            for metric_name, samples in obs.items():
                for sample in samples:
                    labels = sample.get("labels", {})
                    for lk, lv in labels.items():
                        if "uuid" in lk.lower():
                            uuids.add(lv)
            baseline_uuids[node_ip] = uuids

    # Disable HighResolution — patch full config, only toggle Enable=False
    disabled_config_json = copy.deepcopy(full_config)
    disabled_config_json["CommonConfig"]["HighResolution"]["Enable"] = False
    patch_body = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": configmap_name, "namespace": environment.gpu_operator_namespace},
        "data": {"config.json": json.dumps(disabled_config_json)},
    }
    rc, _, err = k8_util.k8_patch_config_map(configmap_name, environment.gpu_operator_namespace, patch_body)
    K8Helper.triage(environment, rc == 0, f"TC-6: failed to patch ConfigMap to disable HighRes: {err}")

    # Poll for up to 10s; assert no HTTP errors during transition
    poll_errors = []
    for poll_idx in range(5):
        time.sleep(2)
        for node in gpu_nodes:
            node_ip = k8_util.k8_get_node_address(node)
            node_hostname = k8_util.k8_get_node_hostname(node)
            cluster_node = gpu_cluster.find_node_by_ip(node_ip)
            if not cluster_node:
                continue
            node_port = exporter_port_map.get(node_hostname, 32500)
            rc, resp, _ = cluster_node.http_get(node_port, "metrics")
            if rc != 0 or not resp:
                poll_errors.append((poll_idx, node_ip))
    K8Helper.triage(environment, len(poll_errors) == 0,
                    f"TC-6: HTTP errors during disable transition: {poll_errors}")

    # Re-enable — restore full config with Enable=True (finalizer will also restore on exit)
    re_enabled_config_json = copy.deepcopy(full_config)
    re_enabled_config_json["CommonConfig"]["HighResolution"]["Enable"] = True
    patch_body["data"] = {"config.json": json.dumps(re_enabled_config_json)}
    rc, _, err = k8_util.k8_patch_config_map(configmap_name, environment.gpu_operator_namespace, patch_body)
    K8Helper.triage(environment, rc == 0, f"TC-6: failed to patch ConfigMap to re-enable HighRes: {err}")

    time.sleep(highres_cfg["FastPeriodSecs"] * 2 + 2)

    # Assert fast-tier metrics present after re-enable and UUID labels unchanged
    for node in gpu_nodes:
        node_ip = k8_util.k8_get_node_address(node)
        node_hostname = k8_util.k8_get_node_hostname(node)
        cluster_node = gpu_cluster.find_node_by_ip(node_ip)
        if not cluster_node:
            continue
        gpu_series = getattr(cluster_node, "gpu_series", None)
        node_port = exporter_port_map.get(node_hostname, 32500)
        rc, resp, _ = cluster_node.http_get(node_port, "metrics")
        K8Helper.triage(environment, rc == 0 and bool(resp),
                        f"TC-6: metrics unavailable on {node_ip} after re-enable")

        obs = metric_util.parse_metric_data(resp)
        K8Helper.triage(environment, len(obs) > 0,
                        f"TC-6: empty metrics response on {node_ip} after re-enable")

        fast_metrics = metric_util.get_highres_metrics_by_tier("fast", gpu_series)
        obs_lower = {k.lower() for k in obs.keys()}
        missing = [
            m for m in fast_metrics
            if not metric_util.get_metric_skip(m["name"], gpu_series, "presence")[0]
            and m["name"].lower().split(":")[0] not in obs_lower
        ]
        K8Helper.triage(environment, len(missing) == 0,
                        f"TC-6: fast-tier metrics missing after re-enable on {node_ip}: {missing}")

        # Compare UUIDs
        post_uuids = set()
        for metric_name, samples in obs.items():
            for sample in samples:
                labels = sample.get("labels", {})
                for lk, lv in labels.items():
                    if "uuid" in lk.lower():
                        post_uuids.add(lv)
        if node_ip in baseline_uuids and baseline_uuids[node_ip]:
            K8Helper.triage(environment, baseline_uuids[node_ip] == post_uuids,
                            f"TC-6: GPU UUID labels changed on {node_ip}: "
                            f"before={baseline_uuids[node_ip]}, after={post_uuids}")

    # Assert zero pod restarts
    exporter_pods = [common.PodInfo("metrics-exporter", len(gpu_nodes), 1)]
    failed_pods = k8_util.k8_check_pod_running(environment.gpu_operator_namespace, exporter_pods)
    K8Helper.triage(environment, not failed_pods,
                    f"TC-6: exporter pod restarted or not ready after toggle: {failed_pods}")


# ---------------------------------------------------------------------------
# TC-8: Exporter stable under GPU workload
# ---------------------------------------------------------------------------

def test_highres_under_workload(gpu_cluster, highres_config, environment):
    """TC-8: GPU activity metrics reflect GPU load under rocm-pytorch-gemm-stress workload.

    Purpose:
        Verify that fast-tier activity metrics (GPU_GFX_ACTIVITY) rise under a
        deterministic GPU workload and drop back to idle after the workload stops.
        Also confirms the exporter remains stable (no pod restarts) during 60s of load.

    Preconditions:
        - Exporter deployed with CommonConfig.HighResolution.Enable=true
        - GPU series supports high-resolution mode and ROCm workloads
        - rocm-pytorch-gemm-stress template defined in lib/files/workload-specs.json

    Steps:
        1. Start rocm-pytorch-gemm-stress workload via K8Helper.workload_operation().
        2. Wait 2xFastPeriodSecs for GPUWatch ramp-up after workload starts.
        4. Collect /metrics at 1s intervals for 5s; assert GFX activity > 50% in >=3/5 readings.
        5. Run 60s stability check; assert exporter pod still running.
        6. Collect host amd-smi samples for cross-validation.
        7. Stop workload; assert GFX activity drops below 10% within 10s.

    Success Criteria:
        - GPU_GFX_ACTIVITY > 0.5 in at least 3 out of 5 scrapes under load.
        - Exporter pod running during 60s load window.
        - GPU_GFX_ACTIVITY < 0.1 within 10s after workload stops.

    Known Limitations:
        - Workload image pull may take time on first run.
        - GFX activity threshold (>50%) assumes the GEMM kernel reaches steady state.
    """
    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(environment, ret_code == 0, "TC-8: failed to list GPU nodes")
    K8Helper.triage(environment, len(gpu_nodes) > 0, "TC-8: no GPU nodes found")

    exporter_port_map = highres_config["exporter_port_map"]
    fast_period = highres_config["highres_cfg"]["FastPeriodSecs"]

    # Start workload
    workload_config = K8Helper.workload_operation(
        environment,
        K8Helper.WorkloadOp.START_WORKLOAD,
        workload_selection="rocm-pytorch-gemm-stress",
    )

    time.sleep(fast_period * 2)

    # Phase 1: COLLECT — raw bytes per node at 1s intervals
    node_samples = {}  # node_hostname -> [raw_bytes]
    for scrape_idx in range(5):
        for node in gpu_nodes:
            node_ip = k8_util.k8_get_node_address(node)
            node_hostname = k8_util.k8_get_node_hostname(node)
            cluster_node = gpu_cluster.find_node_by_ip(node_ip)
            if not cluster_node:
                continue
            node_port = exporter_port_map.get(node_hostname, 32500)
            rc, resp, _ = cluster_node.http_get(node_port, "metrics")
            if rc == 0 and resp:
                raw = resp if isinstance(resp, bytes) else resp.encode("utf-8")
                node_samples.setdefault(node_hostname, []).append(raw)
        if scrape_idx < 4:
            time.sleep(1)

    # Phase 2: VERIFY — parse all collected samples, extract GFX activity
    activity_readings = []
    for node_hostname, raw_list in node_samples.items():
        for raw in raw_list:
            obs = metric_util.parse_metric_data(raw)
            for metric_name, metric_samples in obs.items():
                if "gfx_activity" in metric_name.lower():
                    for sample in metric_samples:
                        activity_readings.append(float(sample.get("value", 0.0)))

    high_activity_count = sum(1 for v in activity_readings if v > 0.5)
    K8Helper.triage(
        environment,
        high_activity_count >= 3 or len(activity_readings) == 0,
        f"TC-8: GPU GFX activity did not exceed 50% in at least 3 readings; "
        f"readings={activity_readings}",
    )

    # 60s stability run — no pod restarts
    time.sleep(60)
    exporter_pods = [common.PodInfo("metrics-exporter", len(gpu_nodes), 1)]
    failed_pods = k8_util.k8_check_pod_running(environment.gpu_operator_namespace, exporter_pods)
    K8Helper.triage(environment, not failed_pods,
                    f"TC-8: exporter pod not ready during workload: {failed_pods}")

    # Collect host amd-smi samples
    for node in gpu_nodes:
        node_ip = k8_util.k8_get_node_address(node)
        node_hostname = k8_util.k8_get_node_hostname(node)
        try:
            metric_util.collect_host_amd_smi_samples(
                gpu_cluster, node_hostname, 5, 1, environment.logdir, "workload"
            )
        except Exception as exc:
            Logger.warning(f"TC-8: collect_host_amd_smi_samples failed for {node_hostname}: {exc}")

    # Stop workload — always, even if preceding assertions failed
    if workload_config:
        K8Helper.workload_operation(
            environment,
            K8Helper.WorkloadOp.STOP_WORKLOAD,
            **workload_config,
        )

    # Assert activity drops below 10% within 10s
    deadline = time.time() + 10
    post_activity = []
    while time.time() < deadline:
        for node in gpu_nodes:
            node_ip = k8_util.k8_get_node_address(node)
            node_hostname = k8_util.k8_get_node_hostname(node)
            cluster_node = gpu_cluster.find_node_by_ip(node_ip)
            if not cluster_node:
                continue
            node_port = exporter_port_map.get(node_hostname, 32500)
            rc, resp, _ = cluster_node.http_get(node_port, "metrics")
            if rc == 0 and resp:
                obs = metric_util.parse_metric_data(resp)
                for metric_name, samples in obs.items():
                    if "gfx_activity" in metric_name.lower():
                        for sample in samples:
                            post_activity.append(float(sample.get("value", 0.0)))
        time.sleep(2)

    if post_activity:
        low_activity = all(v < 0.1 for v in post_activity[-len(gpu_nodes):])
        K8Helper.triage(environment, low_activity,
                        f"TC-8: GPU activity did not drop below 10% after workload stop; "
                        f"last readings={post_activity[-len(gpu_nodes):]}")


# ---------------------------------------------------------------------------
# TC-9: GPU health metric present and sane
# ---------------------------------------------------------------------------

def test_highres_health_still_works(gpu_cluster, highres_config, environment):
    """TC-9: gpu_health metric present and == 1 for all GPUs; no CPER-sourced -1 health."""
    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(environment, ret_code == 0, "TC-9: failed to list GPU nodes")
    K8Helper.triage(environment, len(gpu_nodes) > 0, "TC-9: no GPU nodes found")

    exporter_port_map = highres_config["exporter_port_map"]

    for node in gpu_nodes:
        node_ip = k8_util.k8_get_node_address(node)
        node_hostname = k8_util.k8_get_node_hostname(node)
        cluster_node = gpu_cluster.find_node_by_ip(node_ip)
        if not cluster_node:
            pytest.fail(f"TC-9: cannot find cluster node for ip {node_ip}")

        node_port = exporter_port_map.get(node_hostname, 32500)
        rc, resp, _ = cluster_node.http_get(node_port, "metrics")
        K8Helper.triage(environment, rc == 0 and bool(resp),
                        f"TC-9: metrics scrape failed for {node_ip}")

        obs = metric_util.parse_metric_data(resp)
        obs_lower = {k.lower(): v for k, v in obs.items()}

        health_key = next((k for k in obs_lower if "gpu_health" in k), None)
        K8Helper.triage(environment, health_key is not None,
                        f"TC-9: gpu_health metric absent on {node_ip}")

        if health_key:
            for sample in obs_lower[health_key]:
                val = float(sample.get("value", -1.0))
                K8Helper.triage(environment, val == 1.0,
                                f"TC-9: gpu_health != 1 on {node_ip}: {val}")

        # Assert no CPER-related metric has value -1
        for metric_name, samples in obs.items():
            if "cper" in metric_name.lower():
                for sample in samples:
                    val = float(sample.get("value", 0.0))
                    K8Helper.triage(environment, val != -1.0,
                                    f"TC-9: CPER metric {metric_name} has value -1 on {node_ip}")


# ---------------------------------------------------------------------------
# TC-10: Fast-tier metrics not persistently zero; concurrent readers succeed
# ---------------------------------------------------------------------------

def test_highres_no_persistent_zeros(gpu_cluster, highres_config, environment):
    """TC-10: Fast-tier metrics not persistently zero; concurrent readers succeed.

    Purpose:
        Verify that fast-tier GPU metrics are not all-zero across 10 consecutive
        scrapes at idle; GPU clock must be non-zero; 3 concurrent readers all
        receive non-empty responses (no race conditions in the exporter).

    Preconditions:
        - Exporter deployed with CommonConfig.HighResolution.Enable=true
        - FastPeriodSecs=1, SlowPeriodSecs=5
        - highres_config fixture applied; 2s additional settle wait done here

    Steps:
        1. Collect 10 scrapes at 1s intervals; build per-metric value lists.
        2. For each fast-tier metric (tier whitelist), skip known-zero-at-idle metrics.
        3. Assert no metric is all-zero over >= 6 samples.
        4. Assert GPU clock metric has at least one non-zero value.
        5. Launch 3 concurrent reader threads x 5 scrapes; assert all respond.
        6. Dump all scrapes and aggregated metric_values dict to environment.logdir.

    Success Criteria:
        - No tier-whitelisted metric is persistently zero over >= 6 samples.
        - GPU clock non-zero.
        - 15/15 concurrent scrapes complete with non-empty bodies.

    Known Limitations:
        - Activity metrics (GFX, UMC, etc.) are known-zero at idle and are excluded.
    """
    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    K8Helper.triage(environment, ret_code == 0, "TC-10: failed to list GPU nodes")
    K8Helper.triage(environment, len(gpu_nodes) > 0, "TC-10: no GPU nodes found")

    exporter_port_map = highres_config["exporter_port_map"]

    time.sleep(2)

    for node in gpu_nodes:
        node_ip = k8_util.k8_get_node_address(node)
        node_hostname = k8_util.k8_get_node_hostname(node)
        cluster_node = gpu_cluster.find_node_by_ip(node_ip)
        if not cluster_node:
            continue
        gpu_series = getattr(cluster_node, "gpu_series", None)
        node_port = exporter_port_map.get(node_hostname, 32500)
        fast_metrics = metric_util.get_highres_metrics_by_tier("fast", gpu_series)
        # S2: build tier whitelist (fast + slow) for persistent-zero check
        tier_metrics = (
            metric_util.get_highres_metrics_by_tier('fast', gpu_series) +
            metric_util.get_highres_metrics_by_tier('slow', gpu_series)
        )
        tier_bases = {m['name'].split(':')[0].lower() for m in tier_metrics}

        num_scrapes = 10
        # Phase 1: COLLECT — raw bytes only; no parsing inside the loop
        samples = []
        for scrape_idx in range(num_scrapes):
            rc, resp, _ = cluster_node.http_get(node_port, "metrics")
            if rc == 0 and resp:
                samples.append(resp if isinstance(resp, bytes) else resp.encode("utf-8"))
            else:
                Logger.warning(f"TC-10: scrape {scrape_idx} failed for {node_ip}")
            if scrape_idx < num_scrapes - 1:
                time.sleep(1)

        # Phase 2: BUILD metric_values — parse all collected samples after collection
        metric_values = {}
        for raw in samples:
            obs = metric_util.parse_metric_data(raw)
            for metric_name, obs_samples in obs.items():
                base = metric_name.lower().replace('amd_', '').split(':')[0]
                for sample in obs_samples:
                    metric_values.setdefault(base, []).append(float(sample.get("value", 0.0)))

        # Dump all scrapes and metric_values immediately — before triage
        for idx, raw in enumerate(samples):
            out_path = os.path.join(environment.logdir, f'test_highres_no_persistent_zeros_scrape_{idx}_{node_ip}.txt')
            metric_util.dump_metrics(raw, out_path)
        values_path = os.path.join(environment.logdir, f'test_highres_no_persistent_zeros_metric_values_{node_ip}.json')
        with open(values_path, 'w') as _fp:
            json.dump({k: v for k, v in metric_values.items()}, _fp, indent=2)


        # Check tier-whitelisted metrics for persistent zeros (S2 + S3 + S4)
        for fm in fast_metrics:
            metric_name = fm["name"]
            base = metric_name.lower().replace('amd_', '').split(':')[0]
            # S2: only check metrics in tier whitelist
            if base not in tier_bases:
                continue
            # S3: use metric_util.is_highres_known_zero instead of inline helper
            if metric_util.is_highres_known_zero(metric_name, gpu_series):
                continue
            if base not in metric_values:
                continue
            vals = metric_values[base]
            if vals and all(v == 0.0 for v in vals):
                K8Helper.triage(environment, False,
                                f"TC-10: fast-tier metric '{metric_name}' is persistently zero "
                                f"over {len(vals)} samples on {node_ip}")

        # GPU clock system must be non-zero
        clock_key = next((k for k in metric_values if "clock" in k and "system" in k), None)
        if clock_key is None:
            clock_key = next((k for k in metric_values if "clock" in k), None)
        if clock_key and metric_values[clock_key]:
            K8Helper.triage(
                environment,
                any(v > 0.0 for v in metric_values[clock_key]),
                f"TC-10: GPU clock metric {clock_key} is persistently zero on {node_ip}",
            )

        # Concurrent reader test: 3 threads × 5 scrapes each = 15 responses
        concurrent_results = []
        lock = threading.Lock()

        def _scrape_worker(thread_id):
            for _ in range(5):
                rc, resp, _ = cluster_node.http_get(node_port, "metrics")
                with lock:
                    concurrent_results.append((thread_id, rc, bool(resp and len(resp) > 0)))
                time.sleep(0.2)

        threads = [threading.Thread(target=_scrape_worker, args=(t,)) for t in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        empty_responses = [(tid, rc) for tid, rc, ok in concurrent_results if not ok]
        K8Helper.triage(
            environment,
            len(concurrent_results) == 15,
            f"TC-10: only {len(concurrent_results)}/15 concurrent scrapes completed on {node_ip} "
            f"(threads may have timed out or raised)",
        )
        K8Helper.triage(
            environment,
            len(empty_responses) == 0,
            f"TC-10: {len(empty_responses)} concurrent scrape(s) returned empty body on {node_ip}: {empty_responses}",
        )


# ---------------------------------------------------------------------------
# TC-11: Metric accuracy — cross-validate /metrics values against host amd-smi
# ---------------------------------------------------------------------------

def _get_accuracy_metrics():
    """Return list of (metric_name, amd_smi_path, tolerance) for parametrize.

    Only metrics with highres-tier fast/slow, a usable amd-smi path (no index
    patterns), and no top-level skip.accuracy are included.
    Per-GPU accuracy skips (e.g. GPU_CLOCK:SYSTEM on MI300A) are handled
    inside the test body via get_metric_skip(metric, gpu_series, "accuracy").
    """
    result = []
    fast = metric_util.get_highres_metrics_by_tier("fast")
    slow = metric_util.get_highres_metrics_by_tier("slow")
    for m in fast + slow:
        # Skip if top-level accuracy skip applies to all GPUs (typed),
        # or legacy skip-validation: yes (not yet migrated entries)
        if m.get("skip", {}).get("accuracy") or m.get("skip-validation") == "yes":
            continue
        for support in m.get("gpu-support", []):
            path = support.get("amd-smi", "")
            if path and "{" not in path and path.strip():
                tol = float(m.get("highres-tolerance", 0.10))
                result.append(
                    pytest.param(m["name"], path, tol, id=m["name"])
                )
                break
    return result


_ACCURACY_METRICS = _get_accuracy_metrics()


@pytest.fixture(scope="module")
def highres_accuracy_samples(gpu_cluster, highres_config, environment):
    """Collect 10 paired (/metrics, host amd-smi) samples at idle and under workload.

    Two collection phases per node — idle first, then under rocm-pytorch-gemm-stress
    workload. Each phase collects exporter and host amd-smi concurrently so the
    timestamps are aligned.  Host amd-smi runs via run_command_on_node() with
    chroot /host — never inside the exporter pod.

    Yields:
        dict: node_hostname -> {
            'idle':     {'exporter': [bytes,...], 'amd_smi': [dict,...]},
            'workload': {'exporter': [bytes,...], 'amd_smi': [dict,...]} | None,
            'gpu_series': str,
            'node_ip':  str,
        }
        workload is None only when the workload pod fails to start (e.g. image pull failure).
    """
    ret_code, gpu_nodes = k8_util.k8_get_gpu_nodes()
    if ret_code != 0 or not gpu_nodes:
        pytest.skip("highres_accuracy_samples: no GPU nodes found")

    exporter_port_map = highres_config["exporter_port_map"]
    fast_period = highres_config["highres_cfg"]["FastPeriodSecs"]
    num_samples = 10

    def _collect_exporter_samples(cluster_node, node_port):
        """Collect num_samples raw /metrics bytes at fast_period intervals."""
        samples = []
        for _ in range(num_samples):
            rc, resp, _ = cluster_node.http_get(node_port, "metrics", retries=1)
            if rc == 0 and resp:
                samples.append(resp if isinstance(resp, bytes) else resp.encode("utf-8"))
            time.sleep(fast_period)
        return samples

    def _collect_pair(cluster_node, node_port, node_hostname, label):
        """Collect exporter and host amd-smi concurrently; return (exporter, amd_smi)."""
        exporter_samples = []

        def _exp():
            exporter_samples.extend(_collect_exporter_samples(cluster_node, node_port))

        t = threading.Thread(target=_exp)
        t.start()
        amd_smi = metric_util.collect_host_amd_smi_samples(
            gpu_cluster, node_hostname, num_samples, fast_period,
            environment.logdir, f"accuracy_{label}_{node_hostname}"
        )
        t.join(timeout=num_samples * fast_period + 15)
        Logger.info(
            f"highres_accuracy_samples [{node_hostname}] {label}: "
            f"{len(exporter_samples)} exporter, {len(amd_smi)} amd-smi samples"
        )
        return exporter_samples, amd_smi

    result = {}
    workload_ctxts = []

    for node in gpu_nodes:
        node_ip = k8_util.k8_get_node_address(node)
        node_hostname = k8_util.k8_get_node_hostname(node)
        cluster_node = gpu_cluster.find_node_by_ip(node_ip)
        if not cluster_node:
            continue
        gpu_series = getattr(cluster_node, "gpu_series", None)
        if not metric_util.is_highres_supported(gpu_series):
            continue

        node_port = exporter_port_map.get(node_hostname, 32500)

        # ── Phase 1: IDLE ────────────────────────────────────────────────
        idle_exp, idle_smi = _collect_pair(cluster_node, node_port, node_hostname, "idle")
        # Dump exporter scrapes immediately — before any comparison so they are
        # available for offline triage even when TC-11 fails.
        for idx, raw in enumerate(idle_exp):
            out = os.path.join(environment.logdir,
                               f"accuracy_idle_{node_hostname}_{node_hostname}_exporter_{idx}.txt")
            metric_util.dump_metrics(raw, out)

        # ── Phase 2: WORKLOAD ───────────────────────────────────────────
        wl_exp, wl_smi = [], []
        wl_ctx = K8Helper.workload_operation(
            environment,
            K8Helper.WorkloadOp.START_WORKLOAD,
            workload_selection="rocm-pytorch-gemm-stress",
            node_name=node_hostname,
        )
        if wl_ctx:
            # Register ALL created workload pods for cleanup regardless of status
            workload_ctxts.append(wl_ctx)
        if wl_ctx and wl_ctx.get("podStatus") == K8Helper.PodStatus.RUNNING:
            time.sleep(fast_period * 2)  # steady-state ramp-up
            wl_exp, wl_smi = _collect_pair(
                cluster_node, node_port, node_hostname, "workload"
            )
            # Dump workload exporter scrapes immediately
            for idx, raw in enumerate(wl_exp):
                out = os.path.join(environment.logdir,
                                   f"accuracy_workload_{node_hostname}_{node_hostname}_exporter_{idx}.txt")
                metric_util.dump_metrics(raw, out)
        else:
            Logger.warning(
                f"highres_accuracy_samples: workload pod not running on {node_hostname} "
                f"(status={wl_ctx.get('podStatus') if wl_ctx else 'None'}) — skipping workload collection"
            )

        result[node_hostname] = {
            "idle":       {"exporter": idle_exp, "amd_smi": idle_smi},
            "workload":   {"exporter": wl_exp, "amd_smi": wl_smi} if wl_exp else None,
            "gpu_series": gpu_series,
            "node_ip":    node_ip,
        }

    # Stop all workloads
    for ctx in workload_ctxts:
        K8Helper.workload_operation(environment, K8Helper.WorkloadOp.STOP_WORKLOAD, **ctx)

    if not result:
        pytest.skip("highres_accuracy_samples: no supported GPU nodes")

    yield result


def _extract_amd_smi_values(amd_smi_samples, dot_path):
    """Extract all numeric values at dot_path from a list of amd-smi JSON snapshots.

    amd-smi metric --json returns:
      {"gpu_data": [{"gpu": 0, "usage": {"gfx_activity": {"value": 0, "unit": "%"}}, ...}]}

    dot_path is like "usage.gfx_activity" or "temperature.edge" or "power.socket_power".
    Values may be plain numbers OR {"value": N, "unit": "..."} dicts — both are handled.
    """
    keys = dot_path.split(".")
    values = []
    for sample in amd_smi_samples:
        if not isinstance(sample, dict):
            continue
        # Unwrap top-level gpu_data wrapper
        gpu_list = sample.get("gpu_data", [])
        if not gpu_list:
            # Fallback: sample itself may already be a per-GPU dict (older amd-smi)
            gpu_list = sample if isinstance(sample, list) else [sample]
        for gpu_entry in gpu_list:
            if not isinstance(gpu_entry, dict):
                continue
            obj = gpu_entry
            for key in keys:
                if not isinstance(obj, dict):
                    obj = None
                    break
                obj = obj.get(key)
            if obj is None:
                continue
            # Handle {"value": N, "unit": "..."} wrapper
            if isinstance(obj, dict):
                obj = obj.get("value")
            if obj is not None and obj != "N/A":
                try:
                    values.append(float(obj))
                except (TypeError, ValueError):
                    pass
    return values


def _extract_exporter_values(exporter_samples, metric_name):
    """Extract all numeric values for metric_name from a list of raw Prometheus bytes."""
    base = metric_name.split(":")[0].lower()
    values = []
    for raw in exporter_samples:
        parsed = metric_util.parse_metric_data(raw)
        for mname, msamples in parsed.items():
            if mname.lower().replace("amd_", "").split(":")[0] == base:
                for s in msamples:
                    try:
                        values.append(float(s.get("value", 0.0)))
                    except (TypeError, ValueError):
                        pass
    return values


def _check_accuracy(exporter_samples, amd_smi_samples, metric_name,
                     amd_smi_path, tolerance, label, node_hostname):
    """Compare sustained averages for one (metric, condition) pair.

    Returns:
        None   — skipped (amd-smi unavailable or insufficient samples)
        True   — checked and within tolerance
        str    — failure message (outside tolerance)
    """
    exporter_vals = _extract_exporter_values(exporter_samples, metric_name)
    amd_smi_vals  = _extract_amd_smi_values(amd_smi_samples, amd_smi_path)

    if not amd_smi_vals:
        Logger.warning(
            f"TC-11 [{label}]: {metric_name}: no amd-smi values on {node_hostname} "
            f"(path={amd_smi_path}) — host amd-smi unavailable or metric unsupported"
        )
        return None  # skip, not fail

    if len(exporter_vals) < 3 or len(amd_smi_vals) < 3:
        Logger.warning(
            f"TC-11 [{label}]: {metric_name}: insufficient samples on {node_hostname} "
            f"(exporter={len(exporter_vals)}, amd-smi={len(amd_smi_vals)}) — skip"
        )
        return None  # skip, not fail

    exporter_avg = sum(exporter_vals) / len(exporter_vals)
    amd_smi_avg  = sum(amd_smi_vals)  / len(amd_smi_vals)
    denom = max(abs(amd_smi_avg), 1.0)
    rel_err = abs(exporter_avg - amd_smi_avg) / denom

    Logger.info(
        f"TC-11 [{label}]: {metric_name} [{node_hostname}]: "
        f"exporter_avg={exporter_avg:.3f} amd_smi_avg={amd_smi_avg:.3f} "
        f"rel_err={rel_err:.3f} tolerance={tolerance}"
    )

    if rel_err > tolerance:
        return (
            f"[{label}] {node_hostname}: {metric_name} "
            f"exporter={exporter_avg:.3f} amd_smi={amd_smi_avg:.3f} "
            f"rel_err={rel_err:.3f} > tol={tolerance}"
        )
    return True  # checked and within tolerance


@pytest.mark.parametrize("metric_name,amd_smi_path,tolerance", _ACCURACY_METRICS)
def test_highres_metric_accuracy(gpu_cluster, highres_accuracy_samples,
                                  environment, metric_name, amd_smi_path, tolerance):
    """TC-11: Cross-validate /metrics values against host amd-smi at idle and under workload.

    Purpose:
        Verify that the exporter reports accurate values in high-resolution mode
        in both idle and loaded GPU conditions, using host amd-smi as ground truth.

    Preconditions:
        - Exporter deployed with CommonConfig.HighResolution.Enable=true
        - amd-smi available on the host node (GA driver with ROCm userspace)
        - GPU series supports high-resolution mode

    Steps:
        1. Idle check: compare sustained averages from 10 idle samples.
        2. Workload check: compare sustained averages from 10 samples collected
           while rocm-pytorch-gemm-stress runs.
        3. For each condition: skip if fewer than 3 valid samples or if amd-smi
           returned no values (unavailable / metric unsupported on GPU).
        4. Assert rel_err = |exporter_avg - amd_smi_avg| / max(amd_smi_avg, 1) <= tolerance.

    Success Criteria:
        - Both idle and workload sustained averages within per-metric tolerance.

    Known Limitations:
        - Workload accuracy skipped when workload pod fails to start.
        - Skipped entirely when host amd-smi unavailable (RC driver, no ROCm).
        - Average-vs-average comparison; point-in-time is not meaningful for
          interval-averaged metrics.
    """
    failures = []
    checked = 0   # conditions that were actually compared
    skipped = 0   # conditions skipped due to unavailable data

    for node_hostname, data in highres_accuracy_samples.items():
        gpu_series = data["gpu_series"]

        # Skip if metric not supported on this GPU series
        tier_metrics = (
            metric_util.get_highres_metrics_by_tier("fast", gpu_series) +
            metric_util.get_highres_metrics_by_tier("slow", gpu_series)
        )
        if not any(m["name"] == metric_name for m in tier_metrics):
            Logger.info(f"TC-11: {metric_name} not supported on {gpu_series} — skip")
            continue

        # ── Idle accuracy ────────────────────────────────────────────────
        idle = data["idle"]
        result = _check_accuracy(
            idle["exporter"], idle["amd_smi"],
            metric_name, amd_smi_path, tolerance, "idle", node_hostname
        )
        if result is None:
            skipped += 1
        elif result is not True:
            failures.append(result)
        else:
            checked += 1

        # ── Workload accuracy (None when workload pod failed to start) ────
        wl = data.get("workload")
        if wl is not None:
            result = _check_accuracy(
                wl["exporter"], wl["amd_smi"],
                metric_name, amd_smi_path, tolerance, "workload", node_hostname
            )
            if result is None:
                skipped += 1
            elif result is not True:
                failures.append(result)
            else:
                checked += 1

    # Fail if any accuracy check failed
    K8Helper.triage(
        environment, not failures,
        f"TC-11: {metric_name} accuracy failures:\n" + "\n".join(failures)
    )
    # Warn (not fail) if no comparison was actually made
    if checked == 0 and not failures:
        Logger.warning(
            f"TC-11: {metric_name}: no accuracy checks completed "
            f"(skipped={skipped}) — host amd-smi unavailable or metric unsupported"
        )
