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

"""
High-Resolution Exporter Test Suite — k8s / Helm-Chart Deployment.

Validates CommonConfig.HighResolution behaviour when the AMD Metrics Exporter
is installed via the device-metrics-exporter Helm chart.

Each test function installs the helm chart independently (via request.addfinalizer
for teardown), following the same per-test deploy/teardown pattern used by all
other test functions in test_metrics_exporter.py in this same directory.

Test plan reference: High-Resolution Exporter — Test Plan (Confluence EN/2143838553)
TC-1  test_highres_disabled_default
TC-2  test_highres_fast_tier_metrics_present
TC-3  test_highres_slow_tier_metrics_present
TC-4  test_highres_unavailable_metrics
TC-5  test_highres_period_validation
TC-6  test_highres_toggle_enable_disable
TC-9  test_highres_health_still_works
TC-10 test_highres_no_persistent_zeros
"""

import copy
import json
import logging
import os
import threading
import time
import urllib.request

import pytest

import lib.common as common
import lib.helm_util as helm_util
import lib.k8_util as k8_util
import lib.metric_util as metric_util
import lib.spec_util as spec_util
from lib.util import K8Helper

Logger = logging.getLogger("k8.exporter.test_highres_exporter")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_EXPORTER_RELEASE   = "device-metrics-exporter"
_CONFIGMAP_NAME     = "highres-exporter-config"
_FAST_PERIOD_SECS   = 1
_SLOW_PERIOD_SECS   = 5
_RAMPUP_SECS        = 4          # 2 × FastPeriodSecs + margin
_HEALTH_POLLING_SECS = 30        # HealthService.PollingRate — gpu_health only appears after
                                 # the first completed poll cycle; scraping too early yields
                                 # an absent metric even though HealthService.Enable=true.
_SERVICE_NAME       = "device-metrics-exporter-amd-metrics-exporter-svc"
_POD_PREFIX         = "amdgpu-metrics-exporter"
_REFERENCE_CONFIG_URL = (
    "https://raw.githubusercontent.com/ROCm/device-metrics-exporter/refs/heads/main/example/config.json"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fetch_reference_config() -> dict:
    """Fetch the reference config.json from upstream at runtime — always current."""
    with urllib.request.urlopen(_REFERENCE_CONFIG_URL, timeout=30) as resp:
        return json.loads(resp.read().decode())


def _build_highres_config(enable: bool,
                          fast_period: int = _FAST_PERIOD_SECS,
                          slow_period: int = _SLOW_PERIOD_SECS,
                          base: dict = None) -> dict:
    """Build a highres config, applying targeted overrides on top of base.

    If base is provided (e.g. reference config), it is deepcopied and only
    HighResolution and MetricsFieldPrefix are overridden — HealthService,
    Fields, Labels and all other settings are preserved.

    If base is None, returns a minimal config (backward-compatible).
    """
    if base is not None:
        cfg = copy.deepcopy(base)
        cfg["CommonConfig"]["HighResolution"] = {
            "Enable":         enable,
            "FastPeriodSecs": fast_period,
            "SlowPeriodSecs": slow_period,
        }
        cfg["CommonConfig"]["MetricsFieldPrefix"] = ""
        return cfg
    # Minimal fallback (no base) — used by TC-5 fresh installs where helm defaults cover the rest
    return {
        "CommonConfig": {
            "HighResolution": {
                "Enable":          enable,
                "FastPeriodSecs":  fast_period,
                "SlowPeriodSecs":  slow_period,
            }
        }
    }


def _write_configmap(config_dict: dict, namespace: str, cm_name: str,
                     environment) -> None:
    """Create or patch a ConfigMap with config_dict as config.json."""
    cfg_file = os.path.join(environment.logdir, f"{cm_name}.json")
    with open(cfg_file, "w") as fp:
        json.dump(config_dict, fp, indent=2)
    rc, _, err = k8_util.k8_create_configmap(namespace, cm_name, cfg_file, "config.json")
    if rc != 0:
        body = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": cm_name, "namespace": namespace},
            "data": {"config.json": json.dumps(config_dict, indent=2)},
        }
        patch_rc, _, patch_err = k8_util.k8_patch_config_map(cm_name, namespace, body)
        if patch_rc != 0:
            pytest.fail(f"_write_configmap: failed to create or patch {cm_name}: {patch_err}")


def _patch_configmap(config_dict: dict, namespace: str,
                     cm_name: str, environment) -> None:
    """Patch an existing ConfigMap with new config_dict content."""
    body = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": cm_name, "namespace": namespace},
        "data": {"config.json": json.dumps(config_dict, indent=2)},
    }
    patch_rc, _, patch_err = k8_util.k8_patch_config_map(cm_name, namespace, body)
    if patch_rc != 0:
        K8Helper.triage(environment, False,
                        f"_patch_configmap: failed to patch {cm_name}: {patch_err}")


def _install_helmchart(gpu_cluster, images, namespace, environment,
                       configmap_name: str = None) -> None:
    """Install (or reinstall) the exporter helm chart with optional ConfigMap."""
    helm_util.helm_uninstall(gpu_cluster, _EXPORTER_RELEASE, namespace)
    helm_util.helm_cleanup(gpu_cluster, _EXPORTER_RELEASE, namespace)

    if images.get("exporter.repo"):
        helm_util.helm_add_repo(
            gpu_cluster,
            images.get("exporter.repo-name"),
            images.get("exporter.repo"),
        )

    values_yaml = os.path.join(environment.logdir, "highres_values.yaml")
    kwargs = {"service.type": "ClusterIP"}
    if configmap_name:
        kwargs["configMap"] = configmap_name

    if spec_util.generate_exporter_helmchart_deployment_config(
        environment.exporter_version, images, values_yaml, **kwargs
    ):
        Logger.info(f"Generated helm values: {values_yaml}")
    else:
        values_yaml = None

    rc, out, err = helm_util.helm_install(
        gpu_cluster, _EXPORTER_RELEASE, namespace,
        images.get("exporter.helm-chart"), environment.exporter_version, values_yaml,
    )
    if rc != 0:
        Logger.error(f"helm install failed — stdout: {out.strip()} stderr: {err.strip()}")
    K8Helper.triage(environment, rc == 0, f"Failed to install {_EXPORTER_RELEASE} helm chart")

    K8Helper.triage(
        environment,
        helm_util.is_helm_chart_healthy(gpu_cluster, _EXPORTER_RELEASE, namespace),
        "Exporter helm chart is in failed state",
    )
    K8Helper.watch_for_daemon_rollout(environment, namespace, len(gpu_cluster.cluster_nodes))

    time.sleep(10)
    gpu_nodes = [n for n in gpu_cluster.cluster_nodes if n.is_gpu_node()]
    pods = [
        common.PodInfo(
            k8_util.k8_get_pod_name(_POD_PREFIX, namespace, n.host_name), 1, 1
        )
        for n in gpu_nodes
    ]
    failed = k8_util.k8_check_pod_running(namespace, pods)
    K8Helper.triage(environment, not failed, f"Exporter pods not ready: {failed}")


@pytest.fixture
def highres_endpoints(gpu_cluster, images, environment):
    """
    Function-scoped fixture: install the exporter helm chart with HighResolution
    enabled, yield a dict with endpoints and the full config for per-test patching.

    Uses the reference config as the ConfigMap base so HealthService, Fields,
    Labels and all other settings are preserved from the upstream reference.

    Teardown: uninstalls helm chart and deletes ConfigMap.
    """
    namespace = environment.exporter_namespace

    if not any(metric_util.is_highres_supported(n.gpu_series)
               for n in gpu_cluster.cluster_nodes if n.is_gpu_node()):
        pytest.skip("No GPU in cluster supports high-resolution mode")

    # Fetch reference config at runtime and build highres config from it
    try:
        ref_config = _fetch_reference_config()
    except Exception as exc:
        pytest.fail(f"highres_endpoints: failed to fetch reference config: {exc}")

    full_cfg = _build_highres_config(
        enable=True, fast_period=_FAST_PERIOD_SECS, slow_period=_SLOW_PERIOD_SECS,
        base=ref_config
    )
    _write_configmap(full_cfg, namespace, _CONFIGMAP_NAME, environment)

    # Clean slate, then install
    helm_util.helm_uninstall(gpu_cluster, _EXPORTER_RELEASE, namespace)
    helm_util.helm_cleanup(gpu_cluster, _EXPORTER_RELEASE, namespace)
    _install_helmchart(gpu_cluster, images, namespace, environment,
                       configmap_name=_CONFIGMAP_NAME)

    Logger.info(f"Waiting {_RAMPUP_SECS}s for GPUWatch ramp-up after enabling HighResolution")
    time.sleep(_RAMPUP_SECS)

    # Active health-check — bounded 30s deadline
    rc_check, ep_check = k8_util.k8_get_endpoints(namespace)
    if rc_check == 0 and _SERVICE_NAME in ep_check:
        for _, ip, port in ep_check.get(_SERVICE_NAME, [])[:1]:
            deadline = time.time() + 30
            reachable = False
            attempt = 0
            while time.time() < deadline:
                rc_hc, out_hc, _ = k8_util.k8_run_curl_cmd(
                    gpu_cluster, ["-sf", "--max-time", "5", f"http://{ip}:{port}/metrics"]
                )
                if rc_hc == 0 and out_hc:
                    Logger.info(f"highres_endpoints: /metrics reachable on {ip}:{port} after {attempt+1} attempt(s)")
                    reachable = True
                    break
                attempt += 1
                time.sleep(2)
            K8Helper.triage(environment, reachable,
                f"highres_endpoints: /metrics not reachable on {ip}:{port} after 30s")

    rc, endpoint_values = k8_util.k8_get_endpoints(namespace)
    K8Helper.triage(environment, rc == 0, "Failed to get k8s endpoints")
    K8Helper.triage(environment, _SERVICE_NAME in endpoint_values,
                    f"No endpoint found for {_SERVICE_NAME}")
    endpoints = endpoint_values.get(_SERVICE_NAME, [])

    yield {"endpoints": endpoints, "full_config": full_cfg}

    # Teardown — runs even if the test raises
    Logger.info("highres_endpoints teardown: uninstalling helm chart and ConfigMap")
    helm_util.helm_uninstall(gpu_cluster, _EXPORTER_RELEASE, namespace)
    helm_util.helm_cleanup(gpu_cluster, _EXPORTER_RELEASE, namespace)
    k8_util.k8_delete_configmap(namespace, _CONFIGMAP_NAME)


def _get_endpoints(namespace, environment) -> list:
    rc, endpoint_values = k8_util.k8_get_endpoints(namespace)
    K8Helper.triage(environment, rc == 0, "Failed to get k8s endpoints")
    K8Helper.triage(environment, _SERVICE_NAME in endpoint_values,
                    f"No endpoint found for {_SERVICE_NAME}")
    return endpoint_values.get(_SERVICE_NAME, [])


def _scrape_endpoint(gpu_cluster, ip: str, port: int, retries: int = 3) -> bytes | None:
    for _ in range(retries):
        rc, out, _ = k8_util.k8_run_curl_cmd(gpu_cluster, ["-sf", f"http://{ip}:{port}/metrics"])
        if rc == 0 and out:
            return out.encode("utf-8") if isinstance(out, str) else out
        time.sleep(1)
    return None


def _metric_names(raw: bytes) -> set:
    return set(metric_util.parse_metric_data(raw).keys())


def _has_label_key(parsed: dict, label_key: str) -> bool:
    for samples in parsed.values():
        for s in samples:
            if label_key in s.get("labels", {}):
                return True
    return False


# ---------------------------------------------------------------------------
# TC-1  test_highres_disabled_default
# ---------------------------------------------------------------------------

def test_highres_disabled_default(request, gpu_cluster, images, environment):
    """
    TC-1: Default helm-chart deploy (no HighResolution config) serves metrics.
    """
    namespace = environment.exporter_namespace

    def _uninstall():
        helm_util.helm_uninstall(gpu_cluster, _EXPORTER_RELEASE, namespace)
        helm_util.helm_cleanup(gpu_cluster, _EXPORTER_RELEASE, namespace)

    request.addfinalizer(_uninstall)
    _uninstall()

    _install_helmchart(gpu_cluster, images, namespace, environment, configmap_name=None)
    time.sleep(5)

    endpoints = _get_endpoints(namespace, environment)
    K8Helper.triage(environment, len(endpoints) > 0, "TC-1: no endpoints found")

    failed = []
    for host, ip, port in endpoints:
        raw = _scrape_endpoint(gpu_cluster, ip, port)
        if raw is None:
            failed.append(f"{ip}:{port}:no-response")
            continue

        names = _metric_names(raw)
        gpu_series = next(
            (n.gpu_series for n in gpu_cluster.cluster_nodes if n.host_name == host), None
        )
        fast = metric_util.get_highres_metrics_by_tier("fast", gpu_series)
        slow = metric_util.get_highres_metrics_by_tier("slow", gpu_series)

        fast_found = sum(1 for m in fast
                         if any(m["name"].split(":")[0].lower() in n.lower() for n in names))
        slow_found = sum(1 for m in slow
                         if any(m["name"].split(":")[0].lower() in n.lower() for n in names))

        Logger.info(f"TC-1 [{ip}:{port}]: fast={fast_found}, slow={slow_found}")
        if fast_found == 0:
            failed.append(f"{ip}:{port}:no-fast-tier")
        if slow_found == 0:
            failed.append(f"{ip}:{port}:no-slow-tier")

    K8Helper.triage(environment, not failed, f"TC-1 failed: {failed}")


# ---------------------------------------------------------------------------
# TC-2  test_highres_fast_tier_metrics_present
# ---------------------------------------------------------------------------

def test_highres_fast_tier_metrics_present(gpu_cluster, highres_endpoints, environment):
    """
    TC-2: Fast-tier metrics present across scrapes; unavailable metrics absent.

    **Purpose**: Verify that all fast-tier metrics for the GPU series appear in every
    /metrics scrape via k8s endpoints while HighResolution mode is active.

    **Preconditions**: highres_endpoints fixture applied; GPU supports high-res mode.

    **Steps**:
      1. Collect 5 scrapes at 1s intervals per endpoint.
      2. Assert all non-skip-validation fast-tier metric base names present in each scrape.
      3. Assert unavailable-tier metrics absent in final scrape.
      4. Dump all scrapes to logdir.

    **Success Criteria**: No fast-tier metric absent; no unavailable metric present.

    **Known Limitations**: Metrics with skip-validation=yes are not checked.
    """
    endpoints = highres_endpoints["endpoints"]

    failed = []
    for host, ip, port in endpoints:
        gpu_series = next(
            (n.gpu_series for n in gpu_cluster.cluster_nodes if n.host_name == host), None
        )
        if not metric_util.is_highres_supported(gpu_series):
            continue

        fast_metrics = metric_util.get_highres_metrics_by_tier("fast", gpu_series)
        samples = []
        for _ in range(5):
            raw = _scrape_endpoint(gpu_cluster, ip, port, retries=1)
            if raw:
                samples.append(raw)
            time.sleep(1.0)

        K8Helper.triage(environment, len(samples) >= 3,
                        f"TC-2: only {len(samples)}/5 scrapes succeeded on {ip}:{port}")

        for idx, raw in enumerate(samples):
            names = _metric_names(raw)
            for m in fast_metrics:
                if metric_util.get_metric_skip(m["name"], gpu_series, "presence")[0]:
                    continue
                base = m["name"].split(":")[0].lower()
                if not any(base in n.lower() for n in names):
                    failed.append(f"{ip}:scrape{idx}:missing:{m['name']}")
                    Logger.error(f"TC-2 scrape {idx}: fast metric '{m['name']}' absent on {ip}")

        last_names = _metric_names(samples[-1])
        for m in metric_util.get_highres_metrics_by_tier("unavailable", gpu_series):
            base = m["name"].split(":")[0].lower()
            if any(base in n.lower() for n in last_names):
                failed.append(f"{ip}:unexpected:{m['name']}")
        # Dump all scrapes to logdir (S5)
        for n_idx, raw in enumerate(samples):
            dump_path = os.path.join(environment.logdir, f"tc2_scrape_{n_idx}_{ip}.txt")
            metric_util.dump_metrics(raw, dump_path)

        Logger.info(f"TC-2 [{ip}]: {len(fast_metrics)} fast metrics checked over {len(samples)} scrapes")

    K8Helper.triage(environment, not failed, f"TC-2 failed: {failed}")


# ---------------------------------------------------------------------------
# TC-3  test_highres_slow_tier_metrics_present
# ---------------------------------------------------------------------------

def test_highres_slow_tier_metrics_present(gpu_cluster, highres_endpoints, environment):
    """
    TC-3: Slow-tier metrics (ECC, VRAM, PCIe bandwidth) present under high-res.

    **Purpose**: Confirm slow-tier metrics appear via k8s endpoints within a 7s window.

    **Preconditions**: highres_endpoints fixture applied; GPU supports high-res mode.

    **Steps**:
      1. Collect 7 scrapes at 1s intervals per endpoint.
      2. Assert all non-skip-validation slow-tier metric base names present in last scrape.
      3. Assert VRAM total > 0.
      4. Dump all scrapes to logdir.

    **Success Criteria**: All slow-tier metrics present; VRAM total positive.

    **Known Limitations**: First 5 scrapes may lack slow-tier data if SlowPeriodSecs > window.
    """
    endpoints = highres_endpoints["endpoints"]

    failed = []
    for host, ip, port in endpoints:
        gpu_series = next(
            (n.gpu_series for n in gpu_cluster.cluster_nodes if n.host_name == host), None
        )
        if not metric_util.is_highres_supported(gpu_series):
            continue

        slow_metrics = metric_util.get_highres_metrics_by_tier("slow", gpu_series)
        samples = []
        for _ in range(7):
            raw = _scrape_endpoint(gpu_cluster, ip, port, retries=1)
            if raw:
                samples.append(raw)
            time.sleep(1.0)

        K8Helper.triage(environment, len(samples) >= 5,
                        f"TC-3: only {len(samples)}/7 scrapes on {ip}:{port}")

        last_parsed = metric_util.parse_metric_data(samples[-1])
        last_names = set(last_parsed.keys())
        for m in slow_metrics:
            if metric_util.get_metric_skip(m["name"], gpu_series, "presence")[0]:
                continue
            base = m["name"].split(":")[0].lower()
            if not any(base in n.lower() for n in last_names):
                failed.append(f"{ip}:missing-slow:{m['name']}")
                Logger.error(f"TC-3: slow-tier metric '{m['name']}' absent on {ip}")
        vram_ok = any(
            "total_vram" in mname.lower() and any(s["value"] > 0 for s in msamples)
            for mname, msamples in last_parsed.items()
        )
        if slow_metrics and not vram_ok:
            failed.append(f"{ip}:vram-total-zero-or-absent")
            Logger.error(f"TC-3: GPU_TOTAL_VRAM absent or zero on {ip}")
        # Dump all scrapes to logdir (S5)
        for n_idx, raw in enumerate(samples):
            dump_path = os.path.join(environment.logdir, f"tc3_scrape_{n_idx}_{ip}.txt")
            metric_util.dump_metrics(raw, dump_path)

        Logger.info(f"TC-3 [{ip}]: {len(slow_metrics)} slow-tier metrics verified")

    K8Helper.triage(environment, not failed, f"TC-3 failed: {failed}")


# ---------------------------------------------------------------------------
# TC-4  test_highres_unavailable_metrics
# ---------------------------------------------------------------------------

def test_highres_unavailable_metrics(gpu_cluster, highres_endpoints, environment):
    """
    TC-4: gpu_afid_errors absent; KFD_PROCESS_ID label absent in high-res mode.
    """
    endpoints = highres_endpoints["endpoints"]

    failed = []
    for host, ip, port in endpoints:
        gpu_series = next(
            (n.gpu_series for n in gpu_cluster.cluster_nodes if n.host_name == host), None
        )
        if not metric_util.is_highres_supported(gpu_series):
            continue

        raw = _scrape_endpoint(gpu_cluster, ip, port)
        K8Helper.triage(environment, raw is not None,
                        f"TC-4: /metrics unreachable on {ip}:{port}")
        parsed = metric_util.parse_metric_data(raw)
        names = set(parsed.keys())

        if any("afid" in n.lower() for n in names):
            failed.append(f"{ip}:gpu_afid_errors-present")
        if _has_label_key(parsed, "KFD_PROCESS_ID"):
            failed.append(f"{ip}:KFD_PROCESS_ID-label-present")

        Logger.info(f"TC-4 [{ip}]: unavailable metrics check done")

    K8Helper.triage(environment, not failed, f"TC-4 failed: {failed}")


# ---------------------------------------------------------------------------
# TC-5  test_highres_period_validation
# ---------------------------------------------------------------------------

def test_highres_period_validation(request, gpu_cluster, images, environment):
    """
    TC-5: Invalid period configs fall back to defaults; helm release stays healthy.

    Per reviewer guidance (Praveen Kumar Shanmugam, 2026-11-11): exporter operates
    with defaults to keep telemetry alive — no crash, no empty response.
    """
    namespace = environment.exporter_namespace

    if not any(metric_util.is_highres_supported(n.gpu_series)
               for n in gpu_cluster.cluster_nodes if n.is_gpu_node()):
        pytest.skip("No high-res capable GPU in cluster")

    invalid_cases = [
        {"FastPeriodSecs": 0,  "SlowPeriodSecs": 0,  "label": "zero-periods"},
        {"FastPeriodSecs": 61, "SlowPeriodSecs": 65,  "label": "fast-out-of-range"},
        {"FastPeriodSecs": 5,  "SlowPeriodSecs": 2,   "label": "slow-less-than-fast"},
    ]

    cm_name = "highres-tc5-invalid-config"

    def _uninstall():
        helm_util.helm_uninstall(gpu_cluster, _EXPORTER_RELEASE, namespace)
        helm_util.helm_cleanup(gpu_cluster, _EXPORTER_RELEASE, namespace)
        k8_util.k8_delete_configmap(namespace, cm_name)

    request.addfinalizer(_uninstall)
    _uninstall()

    for case in invalid_cases:
        label = case["label"]
        Logger.info(f"TC-5: testing invalid config '{label}'")

        cfg = _build_highres_config(
            enable=True,
            fast_period=case["FastPeriodSecs"],
            slow_period=case["SlowPeriodSecs"],
        )
        _write_configmap(cfg, namespace, cm_name, environment)
        _install_helmchart(gpu_cluster, images, namespace, environment,
                           configmap_name=cm_name)
        time.sleep(5)

        K8Helper.triage(
            environment,
            helm_util.is_helm_chart_healthy(gpu_cluster, _EXPORTER_RELEASE, namespace),
            f"TC-5 [{label}]: helm release unhealthy after invalid config",
        )

        endpoints = _get_endpoints(namespace, environment)
        for _, ip, port in endpoints:
            raw = _scrape_endpoint(gpu_cluster, ip, port)
            K8Helper.triage(environment, raw is not None and len(raw) > 0,
                            f"TC-5 [{label}]: /metrics unresponsive on {ip}:{port}")
            break

        Logger.info(f"TC-5 [{label}]: helm healthy and /metrics OK")
        _uninstall()


# ---------------------------------------------------------------------------
# TC-6  test_highres_toggle_enable_disable
# ---------------------------------------------------------------------------

def test_highres_toggle_enable_disable(gpu_cluster, highres_endpoints, environment):
    """
    TC-6: Patch ConfigMap to disable → re-enable high-res; endpoint stays up;
    GPU identity labels are stable across the toggle.
    """
    namespace = environment.exporter_namespace
    endpoints = highres_endpoints["endpoints"]
    full_config = highres_endpoints["full_config"]

    K8Helper.triage(environment, len(endpoints) > 0, "TC-6: no endpoints available")
    host, ip, port = endpoints[0]
    gpu_series = next(
        (n.gpu_series for n in gpu_cluster.cluster_nodes if n.host_name == host), None
    )
    if not metric_util.is_highres_supported(gpu_series):
        pytest.skip(f"TC-6: {gpu_series} not high-res capable")

    # Snapshot identity labels before toggle
    raw_before = _scrape_endpoint(gpu_cluster, ip, port)
    K8Helper.triage(environment, raw_before is not None,
                    f"TC-6: cannot scrape /metrics before toggle on {ip}:{port}")
    parsed_before = metric_util.parse_metric_data(raw_before)
    uuid_before = {
        frozenset(s["labels"].items())
        for msamples in parsed_before.values()
        for s in msamples
        if "GPU_UUID" in s.get("labels", {}) or "gpu_uuid" in s.get("labels", {})
    }

    # Disable high-res — patch only HighResolution.Enable, preserve rest of config
    Logger.info(f"TC-6: disabling HighResolution via ConfigMap patch on {ip}:{port}")
    disabled_cfg = _build_highres_config(enable=False, base=full_config)
    _patch_configmap(disabled_cfg, namespace, _CONFIGMAP_NAME, environment)
    time.sleep(5)

    transition_errors = 0
    for _ in range(5):
        raw = _scrape_endpoint(gpu_cluster, ip, port, retries=1)
        if raw is None:
            transition_errors += 1
        time.sleep(2)

    K8Helper.triage(environment, transition_errors == 0,
                    f"TC-6: {transition_errors} HTTP errors during disable on {ip}:{port}")

    # Re-enable high-res — restore full config
    Logger.info(f"TC-6: re-enabling HighResolution via ConfigMap patch on {ip}:{port}")
    _patch_configmap(full_config, namespace, _CONFIGMAP_NAME, environment)
    time.sleep(_RAMPUP_SECS)

    raw_after = _scrape_endpoint(gpu_cluster, ip, port)
    K8Helper.triage(environment, raw_after is not None,
                    f"TC-6: /metrics not responding after re-enable on {ip}:{port}")

    fast_metrics = metric_util.get_highres_metrics_by_tier("fast", gpu_series)
    names_after = _metric_names(raw_after)
    fast_found = sum(
        1 for m in fast_metrics
        if any(m["name"].split(":")[0].lower() in n.lower() for n in names_after)
    )
    K8Helper.triage(environment, fast_found > 0,
                    f"TC-6: no fast-tier metrics after re-enable on {ip}:{port}")

    parsed_after = metric_util.parse_metric_data(raw_after)
    uuid_after = {
        frozenset(s["labels"].items())
        for msamples in parsed_after.values()
        for s in msamples
        if "GPU_UUID" in s.get("labels", {}) or "gpu_uuid" in s.get("labels", {})
    }
    if uuid_before:
        K8Helper.triage(environment, uuid_before == uuid_after,
                        f"TC-6: GPU identity labels changed after toggle on {ip}:{port}")

    Logger.info(f"TC-6 [{ip}:{port}]: toggle test passed")


# ---------------------------------------------------------------------------
# TC-9  test_highres_health_still_works
# ---------------------------------------------------------------------------

def test_highres_health_still_works(gpu_cluster, highres_endpoints, environment):
    """
    TC-9: gpu_health present and healthy (value=1) in high-res mode.
    """
    endpoints = highres_endpoints["endpoints"]

    # gpu_health is emitted by HealthService which polls on its own PollingRate (default 30s).
    # The metric is absent until the first poll cycle completes — scraping immediately after
    # the exporter ramp-up yields a false-absent result. Wait one full polling interval.
    Logger.info(f"TC-9: waiting {_HEALTH_POLLING_SECS}s for HealthService first poll cycle")
    time.sleep(_HEALTH_POLLING_SECS)

    failed = []
    for host, ip, port in endpoints:
        gpu_series = next(
            (n.gpu_series for n in gpu_cluster.cluster_nodes if n.host_name == host), None
        )
        if not metric_util.is_highres_supported(gpu_series):
            continue

        raw = _scrape_endpoint(gpu_cluster, ip, port)
        K8Helper.triage(environment, raw is not None,
                        f"TC-9: /metrics unreachable on {ip}:{port}")
        parsed = metric_util.parse_metric_data(raw)

        health_found = False
        for mname, msamples in parsed.items():
            if "health" in mname.lower():
                health_found = True
                for s in msamples:
                    if s["value"] != 1:
                        failed.append(f"{ip}:{mname}={s['value']}")
                        Logger.error(f"TC-9: {mname}={s['value']} (expected 1) on {ip}")
        if not health_found:
            failed.append(f"{ip}:gpu_health-absent")
            Logger.error(f"TC-9: gpu_health metric absent entirely on {ip}")

        Logger.info(f"TC-9 [{ip}]: health check done")

    K8Helper.triage(environment, not failed, f"TC-9 failed: {failed}")


# ---------------------------------------------------------------------------
# TC-10  test_highres_no_persistent_zeros
# ---------------------------------------------------------------------------

def test_highres_no_persistent_zeros(gpu_cluster, highres_endpoints, environment):
    """
    TC-10: No fast-tier metric returns a persistent all-zero series; concurrent reads OK.

    **Purpose**: Detect metrics stuck at zero across scrapes via k8s endpoints, filtered
    to tier metrics only, skipping known-zero-at-idle counters.

    **Preconditions**: highres_endpoints fixture applied; GPU supports high-res mode.

    **Steps**:
      1. Collect 10 scrapes at 1s intervals (need >= 6 valid).
      2. Build per-metric value lists (filtered to fast+slow tier bases).
      3. Skip metrics known-zero-at-idle via metric_util.is_highres_known_zero().
      4. Assert clock metric non-zero; soft-fail on other persistent zeros.
      5. Run concurrent-reader test (3 threads × 5 scrapes).
      6. Dump all scrapes and metric_values JSON to logdir.

    **Success Criteria**: Clock non-zero; no unexpected persistent zeros; concurrent reads succeed.

    **Known Limitations**: Activity and ECC counters may legitimately be zero at idle.
    """

    endpoints = highres_endpoints["endpoints"]

    K8Helper.triage(environment, len(endpoints) > 0, "TC-10: no endpoints available")
    host, ip, port = endpoints[0]
    gpu_series = next(
        (n.gpu_series for n in gpu_cluster.cluster_nodes if n.host_name == host), None
    )
    if not metric_util.is_highres_supported(gpu_series):
        pytest.skip(f"TC-10: {gpu_series} not high-res capable")

    # Build tier whitelist for gpu_series (S2)
    tier_bases = set()
    for m in metric_util.get_highres_metrics_by_tier("fast", gpu_series):
        tier_bases.add(m["name"].split(":")[0].lower())
    for m in metric_util.get_highres_metrics_by_tier("slow", gpu_series):
        tier_bases.add(m["name"].split(":")[0].lower())

    samples = []
    for _ in range(10):
        raw = _scrape_endpoint(gpu_cluster, ip, port, retries=1)
        if raw:
            samples.append(raw)
        time.sleep(1.0)

    K8Helper.triage(environment, len(samples) >= 6,
                    f"TC-10: only {len(samples)}/10 scrapes on {ip}:{port}")

    metric_values: dict = {}
    for raw in samples:
        for mname, msamples in metric_util.parse_metric_data(raw).items():
            metric_values.setdefault(mname, [])
            metric_values[mname].extend(s["value"] for s in msamples)

    clock_ok = any(
        "clock" in mname.lower() and any(v > 0 for v in vals)
        for mname, vals in metric_values.items()
    )
    K8Helper.triage(environment, clock_ok,
                    f"TC-10: no non-zero clock metric on {ip}:{port}")

    # Persistent zeros — tier metrics only, skip known-zero-at-idle (S2 S3)
    persistent_zeros = [
        mname for mname, vals in metric_values.items()
        if vals and all(v == 0.0 for v in vals)
        and (not tier_bases or mname.lower().replace("amd_", "") in tier_bases)
        and not metric_util.is_highres_known_zero(mname, gpu_series)
    ]
    if persistent_zeros:
        K8Helper.triage(environment, False,
                        f"TC-10 [{ip}]: {len(persistent_zeros)} tier metrics persistently zero: "
                        f"{persistent_zeros[:5]}")

    # Dump all scrapes and metric_values JSON to logdir (S5)
    for n_idx, raw in enumerate(samples):
        dump_path = os.path.join(environment.logdir, f"tc10_scrape_{n_idx}_{ip}.txt")
        metric_util.dump_metrics(raw, dump_path)
    mv_path = os.path.join(environment.logdir, f"tc10_metric_values_{ip}.json")
    with open(mv_path, "w") as _fp:
        json.dump({k: v for k, v in metric_values.items()}, _fp, indent=2)

    # Concurrent reader test
    concurrent_ok = []
    lock = threading.Lock()

    def _concurrent_scrape():
        for _ in range(5):
            raw = _scrape_endpoint(gpu_cluster, ip, port, retries=1)
            with lock:
                concurrent_ok.append(raw is not None and len(raw) > 0)
            time.sleep(0.5)

    threads = [threading.Thread(target=_concurrent_scrape) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    K8Helper.triage(environment, len(concurrent_ok) == 15,
                    f"TC-10: only {len(concurrent_ok)}/15 concurrent reads completed on {ip}:{port} "
                    f"(threads may have timed out or raised)")
    failed_concurrent = sum(1 for r in concurrent_ok if not r)
    K8Helper.triage(environment, failed_concurrent == 0,
                    f"TC-10: {failed_concurrent}/15 concurrent reads failed on {ip}:{port}")

    Logger.info(f"TC-10 [{ip}:{port}]: persistent-zero and concurrent-reader checks passed")
