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
High-Resolution Exporter Test Suite — Standalone / Docker Container Deployment.

Validates CommonConfig.HighResolution behaviour when the AMD Metrics Exporter
runs as a Docker container.  Config is delivered by writing a modified
/tmp/etc/metrics/config.json on the host (which is volume-mounted into the
container at /etc/metrics/config.json) and restarting the container.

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

import pytest

import lib.metric_util as metric_util
from lib.util import K8Helper

Logger = logging.getLogger("standalone.docker.test_highres_exporter")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_EXPORTER_PORT      = 5000
_FAST_PERIOD_SECS   = 1
_SLOW_PERIOD_SECS   = 5
_RAMPUP_SECS        = 4          # 2 × FastPeriodSecs + margin
_CONTAINER_NAME     = "device-metrics-exporter"
_HOST_CONFIG_PATH   = "/tmp/etc/metrics/config.json"   # mounted into container


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _highres_config_from_reference(reference_config_data: dict) -> dict:
    """Build a highres config from the reference config dict.

    Takes a deepcopy of the reference config and applies highres-specific overrides:
      - CommonConfig.HighResolution.Enable = True
      - CommonConfig.HighResolution.FastPeriodSecs / SlowPeriodSecs
      - CommonConfig.MetricsFieldPrefix = "" (avoid amd_ prefix mismatch in assertions)
      - GPUConfig.Fields and Labels retained from reference (full metric set)
    """
    cfg = copy.deepcopy(reference_config_data)
    cfg["CommonConfig"]["HighResolution"] = {
        "Enable": True,
        "FastPeriodSecs": _FAST_PERIOD_SECS,
        "SlowPeriodSecs": _SLOW_PERIOD_SECS,
    }
    cfg["CommonConfig"]["MetricsFieldPrefix"] = ""
    return cfg


def _shell_quote(s: str) -> str:
    """Minimal shell quoting: wrap in single quotes, escape embedded single quotes."""
    return "'" + s.replace("'", "'\\''") + "'"


def _write_host_config(node, config_dict: dict, environment) -> None:
    """Write config_dict to the host-side config path that is volume-mounted into the container."""
    config_json = json.dumps(config_dict, indent=2)
    tmp = "/tmp/_highres_cfg_tmp.json"
    rc, _, err = node.run_command(f"printf '%s' {_shell_quote(config_json)} > {tmp}")
    K8Helper.triage(environment, rc == 0, f"Failed to write temp config: {err}")
    rc, _, err = node.run_command(f"mkdir -p $(dirname {_HOST_CONFIG_PATH}) && cp {tmp} {_HOST_CONFIG_PATH}")
    K8Helper.triage(environment, rc == 0, f"Failed to copy config to {_HOST_CONFIG_PATH}: {err}")


def _restart_container(node, environment) -> None:
    """Restart the exporter container and wait for /metrics to respond."""
    rc, _, err = node.run_command(f"docker restart {_CONTAINER_NAME}")
    K8Helper.triage(environment, rc == 0, f"Failed to restart container: {err}")
    for _ in range(15):
        rc, _, _ = node.run_command(
            "curl -s -o /dev/null -w '%{http_code}' http://localhost:5000/metrics | grep -q 200"
        )
        if rc == 0:
            break
        time.sleep(2)
    K8Helper.triage(environment, rc == 0,
                    f"Container did not respond on :5000 after restart on {node.ip_address}")


def _apply_config_and_restart(node, config_dict: dict, environment) -> None:
    """Write new config to host path and restart the container to pick it up."""
    _write_host_config(node, config_dict, environment)
    _restart_container(node, environment)


def _scrape(node, retries: int = 3) -> bytes | None:
    """Scrape /metrics; return raw bytes or None on failure."""
    for _ in range(retries):
        rc, content, _ = node.http_get(_EXPORTER_PORT, "metrics")
        if rc == 0 and content:
            return content
        time.sleep(1)
    return None


def _scrape_n(node, n: int, interval: float) -> list:
    """Collect *n* scrapes spaced *interval* seconds apart. Returns list of bytes."""
    samples = []
    for _ in range(n):
        raw = _scrape(node)
        if raw is not None:
            samples.append(raw)
        time.sleep(interval)
    return samples


def _metric_names(raw_bytes: bytes) -> set:
    """Return set of metric family names from a raw Prometheus scrape."""
    parsed = metric_util.parse_metric_data(raw_bytes)
    return set(parsed.keys())


def _has_label_key(parsed: dict, label_key: str) -> bool:
    """Return True if any sample across all metrics has the given label key."""
    for samples in parsed.values():
        for s in samples:
            if label_key in s.get("labels", {}):
                return True
    return False


def _gpu_nodes(gpu_cluster):
    return [n for n in gpu_cluster.cluster_nodes if n.is_gpu_node()]


# ---------------------------------------------------------------------------
# Module-scoped fixture — highres_config_docker
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def highres_config_docker(gpu_cluster, run_exporter_docker_container, reference_config, environment):
    """Enable HighResolution mode in the Docker container via host config file.

    Builds the config by applying targeted overrides on top of the reference config
    rather than a minimal rebuild — retains HealthService, Fields, Labels etc.

    Teardown: restores the original reference config (HighResolution disabled by default).

    Yields:
        dict: {"highres_cfg": config_dict, "full_config": full_config, "nodes": list[cluster_node]}
    """
    _, reference_config_data = reference_config

    gpu_nodes = _gpu_nodes(gpu_cluster)
    if not gpu_nodes:
        pytest.skip("No GPU nodes available for high-res testing")

    supported = any(
        metric_util.is_highres_supported(n.gpu_series)
        for n in gpu_nodes
        if n.gpu_series
    )
    if not supported:
        pytest.skip(
            f"No GPU in cluster supports high-resolution mode "
            f"(series: {[n.gpu_series for n in gpu_nodes]})"
        )

    full_cfg = _highres_config_from_reference(reference_config_data)
    highres_cfg = full_cfg["CommonConfig"]["HighResolution"]

    for node in gpu_nodes:
        _apply_config_and_restart(node, full_cfg, environment)

    Logger.info(f"Waiting {_RAMPUP_SECS}s for GPUWatch ramp-up after enabling HighResolution")
    time.sleep(_RAMPUP_SECS)

    for node in gpu_nodes:
        deadline = time.time() + 30
        reachable = False
        attempt = 0
        while time.time() < deadline:
            raw = _scrape(node, retries=1)
            if raw is not None:
                Logger.info(f"highres_config_docker: /metrics reachable on {node.ip_address} after {attempt+1} attempt(s)")
                reachable = True
                break
            attempt += 1
            time.sleep(2)
        if not reachable:
            pytest.fail(f"highres_config_docker: /metrics not reachable on {node.ip_address} after 30s")

    yield {"highres_cfg": highres_cfg, "full_config": full_cfg, "nodes": gpu_nodes}

    # Teardown: restore the reference config (HighResolution.Enable=false by default)
    Logger.info("Restoring reference exporter config (HighResolution disabled)")
    restore_cfg = copy.deepcopy(reference_config_data)
    for node in gpu_nodes:
        try:
            _apply_config_and_restart(node, restore_cfg, environment)
        except Exception as exc:
            Logger.warning(f"Failed to restore config on {node.ip_address}: {exc}")


# ---------------------------------------------------------------------------
# TC-1  test_highres_disabled_default
# ---------------------------------------------------------------------------

def test_highres_disabled_default(gpu_cluster, run_exporter_docker_container, environment):
    """
    TC-1: Default Docker container serves both fast-tier and slow-tier metrics.

    No HighResolution section in config — verify baseline metrics endpoint works
    and both tiers are present.
    """
    failed_nodes = []
    for node in _gpu_nodes(gpu_cluster):
        raw = _scrape(node)
        if raw is None:
            failed_nodes.append(node.ip_address)
            Logger.error(f"TC-1: /metrics unreachable on {node.ip_address}")
            continue

        names = _metric_names(raw)
        fast_metrics = metric_util.get_highres_metrics_by_tier("fast", node.gpu_series)
        slow_metrics = metric_util.get_highres_metrics_by_tier("slow", node.gpu_series)

        fast_found = sum(
            1 for m in fast_metrics
            if any(m["name"].split(":")[0].lower() in n.lower() for n in names)
        )
        slow_found = sum(
            1 for m in slow_metrics
            if any(m["name"].split(":")[0].lower() in n.lower() for n in names)
        )
        Logger.info(f"TC-1 [{node.ip_address}]: fast={fast_found}, slow={slow_found}")

        if fast_found == 0:
            failed_nodes.append(f"{node.ip_address}:no-fast-tier")
        if slow_found == 0:
            failed_nodes.append(f"{node.ip_address}:no-slow-tier")

    K8Helper.triage(environment, not failed_nodes,
                    f"TC-1 failed on nodes: {failed_nodes}")


# ---------------------------------------------------------------------------
# TC-2  test_highres_fast_tier_metrics_present
# ---------------------------------------------------------------------------

def test_highres_fast_tier_metrics_present(gpu_cluster, highres_config_docker, environment):
    """
    TC-2: Fast-tier metrics present and unavailable metrics absent in high-res mode.

    **Purpose**: Verify fast-tier metrics appear in every scrape and unavailable ones are absent.

    **Preconditions**: highres_config_docker fixture applied; GPU supports high-res mode.

    **Steps**:
      1. Collect 5 scrapes at 1s intervals.
      2. Assert all non-skip-validation fast-tier metrics present in each scrape.
      3. Assert unavailable-tier metrics absent in final scrape.
      4. Dump all scrapes to logdir.

    **Success Criteria**: No fast-tier metric absent; no unavailable metric present.

    **Known Limitations**: Metrics with skip-validation=yes are not checked.
    """
    failed_nodes = []
    for node in highres_config_docker["nodes"]:
        if not metric_util.is_highres_supported(node.gpu_series):
            continue

        fast_metrics = metric_util.get_highres_metrics_by_tier("fast", node.gpu_series)
        samples = _scrape_n(node, n=5, interval=1.0)
        K8Helper.triage(environment, len(samples) >= 3,
                        f"TC-2: only {len(samples)}/5 scrapes on {node.ip_address}")

        for idx, raw in enumerate(samples):
            names = _metric_names(raw)
            for m in fast_metrics:
                if metric_util.get_metric_skip(m["name"], node.gpu_series, "presence")[0]:
                    continue
                base = m["name"].split(":")[0].lower()
                if not any(base in n.lower() for n in names):
                    failed_nodes.append(f"{node.ip_address}:scrape{idx}:missing:{m['name']}")
                    Logger.error(f"TC-2 scrape {idx}: fast metric '{m['name']}' absent on {node.ip_address}")

        # Unavailable metrics must be absent
        last_names = _metric_names(samples[-1])
        for m in metric_util.get_highres_metrics_by_tier("unavailable", node.gpu_series):
            base = m["name"].split(":")[0].lower()
            if any(base in n.lower() for n in last_names):
                failed_nodes.append(f"{node.ip_address}:unexpected:{m['name']}")
        # Dump all scrapes to logdir (S5)
        for n_idx, raw in enumerate(samples):
            dump_path = os.path.join(environment.logdir, f"tc2_scrape_{n_idx}_{node.ip_address}.txt")
            metric_util.dump_metrics(raw, dump_path)

        Logger.info(f"TC-2 [{node.ip_address}]: {len(fast_metrics)} fast-tier metrics checked over {len(samples)} scrapes")

    K8Helper.triage(environment, not failed_nodes, f"TC-2 failed: {failed_nodes}")


# ---------------------------------------------------------------------------
# TC-3  test_highres_slow_tier_metrics_present
# ---------------------------------------------------------------------------

def test_highres_slow_tier_metrics_present(gpu_cluster, highres_config_docker, environment):
    """
    TC-3: Slow-tier metrics (ECC, VRAM, PCIe bandwidth) present under high-res.

    **Purpose**: Confirm slow-tier metrics appear in /metrics within a 7s window
    while HighResolution mode is active in the Docker container.

    **Preconditions**: highres_config_docker fixture applied; GPU supports high-res mode.

    **Steps**:
      1. Collect 7 scrapes at 1s intervals.
      2. Assert all non-skip-validation slow-tier metric base names present in last scrape.
      3. Assert VRAM total > 0.
      4. Dump all scrapes to logdir.

    **Success Criteria**: All slow-tier metrics present; VRAM total positive.

    **Known Limitations**: First 5 scrapes may lack slow-tier data if SlowPeriodSecs > window.
    """
    failed_nodes = []
    for node in highres_config_docker["nodes"]:
        if not metric_util.is_highres_supported(node.gpu_series):
            continue

        slow_metrics = metric_util.get_highres_metrics_by_tier("slow", node.gpu_series)
        samples = _scrape_n(node, n=7, interval=1.0)
        K8Helper.triage(environment, len(samples) >= 5,
                        f"TC-3: only {len(samples)}/7 scrapes on {node.ip_address}")

        last_parsed = metric_util.parse_metric_data(samples[-1])
        last_names = set(last_parsed.keys())

        # Assert all supported slow-tier metrics are present
        for m in slow_metrics:
            if metric_util.get_metric_skip(m["name"], node.gpu_series, "presence")[0]:
                continue
            base = m["name"].split(":")[0].lower()
            if not any(base in n.lower() for n in last_names):
                failed_nodes.append(f"{node.ip_address}:missing-slow:{m['name']}")
                Logger.error(f"TC-3: slow-tier metric '{m['name']}' absent on {node.ip_address}")

        # VRAM total must be present and positive
        vram_ok = False
        for mname, msamples in last_parsed.items():
            if "total_vram" in mname.lower():
                for s in msamples:
                    if s["value"] > 0:
                        vram_ok = True
        if slow_metrics and not vram_ok:
            failed_nodes.append(f"{node.ip_address}:vram-total-zero-or-absent")
            Logger.error(f"TC-3: GPU_TOTAL_VRAM absent or zero on {node.ip_address}")
        # Dump all scrapes to logdir (S5)
        for n_idx, raw in enumerate(samples):
            dump_path = os.path.join(environment.logdir, f"tc3_scrape_{n_idx}_{node.ip_address}.txt")
            metric_util.dump_metrics(raw, dump_path)

        Logger.info(f"TC-3 [{node.ip_address}]: {len(slow_metrics)} slow-tier metrics verified")

    K8Helper.triage(environment, not failed_nodes, f"TC-3 failed: {failed_nodes}")


# ---------------------------------------------------------------------------
# TC-4  test_highres_unavailable_metrics
# ---------------------------------------------------------------------------

def test_highres_unavailable_metrics(gpu_cluster, highres_config_docker, environment):
    """
    TC-4: gpu_afid_errors absent; KFD_PROCESS_ID label absent in high-res mode.
    """
    failed_nodes = []
    for node in highres_config_docker["nodes"]:
        if not metric_util.is_highres_supported(node.gpu_series):
            continue

        raw = _scrape(node)
        K8Helper.triage(environment, raw is not None,
                        f"TC-4: /metrics unreachable on {node.ip_address}")
        parsed = metric_util.parse_metric_data(raw)
        names = set(parsed.keys())

        if any("afid" in n.lower() for n in names):
            failed_nodes.append(f"{node.ip_address}:gpu_afid_errors-present")

        if _has_label_key(parsed, "KFD_PROCESS_ID"):
            failed_nodes.append(f"{node.ip_address}:KFD_PROCESS_ID-label-present")

        Logger.info(f"TC-4 [{node.ip_address}]: unavailable metrics check done")

    K8Helper.triage(environment, not failed_nodes, f"TC-4 failed: {failed_nodes}")


# ---------------------------------------------------------------------------
# TC-5  test_highres_period_validation
# ---------------------------------------------------------------------------

def test_highres_period_validation(request, gpu_cluster, run_exporter_docker_container, reference_config, environment):
    """
    TC-5: Invalid period configs fall back to defaults; container does not crash.

    Uses request.addfinalizer to restore valid config regardless of which
    iteration fails.
    """
    _, reference_config_data = reference_config
    invalid_configs = [
        {"FastPeriodSecs": 0,  "SlowPeriodSecs": 0,  "label": "zero-periods"},
        {"FastPeriodSecs": 61, "SlowPeriodSecs": 65,  "label": "fast-out-of-range"},
        {"FastPeriodSecs": 5,  "SlowPeriodSecs": 2,   "label": "slow-less-than-fast"},
    ]

    for node in _gpu_nodes(gpu_cluster):
        if not metric_util.is_highres_supported(node.gpu_series):
            continue

        # Register finalizer — restores reference config (HighResolution disabled)
        # regardless of which iteration fails, honoring the fixture contract.
        restore_cfg = copy.deepcopy(reference_config_data)
        def _restore(n=node, cfg=restore_cfg):
            try:
                _apply_config_and_restart(n, cfg, environment)
                time.sleep(_RAMPUP_SECS)
            except Exception as exc:
                Logger.warning(f"TC-5 finalizer: failed to restore config on {n.ip_address}: {exc}")
        request.addfinalizer(_restore)

        for case in invalid_configs:
            label = case["label"]
            # Build from reference base, only override the HighResolution period values
            test_cfg = copy.deepcopy(reference_config_data)
            test_cfg["CommonConfig"]["HighResolution"] = {
                "Enable": True,
                "FastPeriodSecs": case["FastPeriodSecs"],
                "SlowPeriodSecs": case["SlowPeriodSecs"],
            }
            test_cfg["CommonConfig"]["MetricsFieldPrefix"] = ""
            Logger.info(f"TC-5 [{node.ip_address}]: testing '{label}'")
            _apply_config_and_restart(node, test_cfg, environment)
            time.sleep(3)

            # Container must still be running
            rc, out, _ = node.run_command(f"docker inspect --format='{{{{.State.Running}}}}' {_CONTAINER_NAME}")
            K8Helper.triage(environment, rc == 0 and "true" in out.lower(),
                            f"TC-5 [{label}]: container not running on {node.ip_address}")

            # /metrics must still respond
            raw = _scrape(node)
            K8Helper.triage(environment, raw is not None and len(raw) > 0,
                            f"TC-5 [{label}]: /metrics unresponsive on {node.ip_address}")

            Logger.info(f"TC-5 [{node.ip_address}] [{label}]: container running and /metrics OK")

        break  # Test once on the first capable node


# ---------------------------------------------------------------------------
# TC-6  test_highres_toggle_enable_disable
# ---------------------------------------------------------------------------

def test_highres_toggle_enable_disable(request, gpu_cluster, highres_config_docker, environment):
    """
    TC-6: Toggle high-res on/off; endpoint stays up during transition; labels stable.

    Uses request.addfinalizer to restore the fixture config — guarantees restoration
    even if the test fails partway through.
    """
    for node in highres_config_docker["nodes"]:
        if not metric_util.is_highres_supported(node.gpu_series):
            continue

        # Snapshot GPU identity labels before toggle
        raw_before = _scrape(node)
        K8Helper.triage(environment, raw_before is not None,
                        f"TC-6: cannot scrape /metrics before toggle on {node.ip_address}")
        parsed_before = metric_util.parse_metric_data(raw_before)
        uuid_before = {
            frozenset(s["labels"].items())
            for msamples in parsed_before.values()
            for s in msamples
            if "GPU_UUID" in s.get("labels", {}) or "gpu_uuid" in s.get("labels", {})
        }

        original_cfg = highres_config_docker["full_config"]

        # Register finalizer — restores fixture contract even if test fails midway.
        # TC-6 is responsible for honoring the fixture contract: when this test exits
        # (pass or fail), the exporter must be in the same state the fixture established.
        def _restore(n=node, cfg=original_cfg):
            try:
                _apply_config_and_restart(n, cfg, environment)
                time.sleep(_RAMPUP_SECS)
            except Exception as exc:
                Logger.warning(f"TC-6 finalizer: failed to restore config on {n.ip_address}: {exc}")
        request.addfinalizer(_restore)

        # Disable high-res — toggle only Enable, keep rest of config intact
        Logger.info(f"TC-6 [{node.ip_address}]: disabling HighResolution")
        disabled_cfg = copy.deepcopy(original_cfg)
        disabled_cfg["CommonConfig"]["HighResolution"]["Enable"] = False
        _apply_config_and_restart(node, disabled_cfg, environment)

        # Scrape every 2s for 10s — no errors allowed during transition
        transition_errors = 0
        for _ in range(5):
            raw = _scrape(node, retries=1)
            if raw is None:
                transition_errors += 1
            time.sleep(2)

        K8Helper.triage(environment, transition_errors == 0,
                        f"TC-6: {transition_errors} HTTP errors during disable on {node.ip_address}")

        # Re-enable and verify — finalizer will do the actual fixture restore on exit
        Logger.info(f"TC-6 [{node.ip_address}]: re-enabling HighResolution")
        _apply_config_and_restart(node, original_cfg, environment)
        time.sleep(_RAMPUP_SECS)

        raw_after = _scrape(node)
        K8Helper.triage(environment, raw_after is not None,
                        f"TC-6: /metrics not responding after re-enable on {node.ip_address}")

        # Fast-tier metrics must be back
        fast_metrics = metric_util.get_highres_metrics_by_tier("fast", node.gpu_series)
        names_after = _metric_names(raw_after)
        fast_found = sum(
            1 for m in fast_metrics
            if any(m["name"].split(":")[0].lower() in n.lower() for n in names_after)
        )
        K8Helper.triage(environment, fast_found > 0,
                        f"TC-6: no fast-tier metrics after re-enable on {node.ip_address}")

        # GPU identity labels must be unchanged
        parsed_after = metric_util.parse_metric_data(raw_after)
        uuid_after = {
            frozenset(s["labels"].items())
            for msamples in parsed_after.values()
            for s in msamples
            if "GPU_UUID" in s.get("labels", {}) or "gpu_uuid" in s.get("labels", {})
        }
        if uuid_before:
            K8Helper.triage(environment, uuid_before == uuid_after,
                            f"TC-6: GPU identity labels changed after toggle on {node.ip_address}")

        Logger.info(f"TC-6 [{node.ip_address}]: toggle test passed")
        break  # Test on first capable node


# ---------------------------------------------------------------------------
# TC-9  test_highres_health_still_works
# ---------------------------------------------------------------------------

def test_highres_health_still_works(gpu_cluster, highres_config_docker, environment):
    """
    TC-9: gpu_health present and healthy (value=1) in high-res mode.
    """
    failed_nodes = []
    for node in highres_config_docker["nodes"]:
        if not metric_util.is_highres_supported(node.gpu_series):
            continue

        raw = _scrape(node)
        K8Helper.triage(environment, raw is not None,
                        f"TC-9: /metrics unreachable on {node.ip_address}")
        parsed = metric_util.parse_metric_data(raw)

        health_found = False
        for metric_name, msamples in parsed.items():
            if "health" in metric_name.lower():
                health_found = True
                for s in msamples:
                    if s["value"] != 1:
                        failed_nodes.append(f"{node.ip_address}:{metric_name}={s['value']}")
                        Logger.error(f"TC-9: {metric_name}={s['value']} (expected 1) on {node.ip_address}")
        if not health_found:
            failed_nodes.append(f"{node.ip_address}:gpu_health-absent")
            Logger.error(f"TC-9: gpu_health metric absent entirely on {node.ip_address}")

        Logger.info(f"TC-9 [{node.ip_address}]: health check done")

    K8Helper.triage(environment, not failed_nodes, f"TC-9 failed: {failed_nodes}")


# ---------------------------------------------------------------------------
# TC-10  test_highres_no_persistent_zeros
# ---------------------------------------------------------------------------

def test_highres_no_persistent_zeros(gpu_cluster, highres_config_docker, environment):
    """
    TC-10: No fast-tier metric returns a persistent all-zero series; concurrent reads OK.

    **Purpose**: Detect metrics stuck at zero across scrapes, filtered to tier metrics only,
    skipping known-zero-at-idle counters (ECC errors, XGMI when inactive).

    **Preconditions**: highres_config_docker fixture applied; GPU supports high-res mode.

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
    gpu_series = None
    for node in highres_config_docker["nodes"]:
        if metric_util.is_highres_supported(node.gpu_series):
            gpu_series = node.gpu_series
            break

    tier_bases = set()
    for m in metric_util.get_highres_metrics_by_tier("fast", gpu_series):
        tier_bases.add(m["name"].split(":")[0].lower())
    for m in metric_util.get_highres_metrics_by_tier("slow", gpu_series):
        tier_bases.add(m["name"].split(":")[0].lower())

    for node in highres_config_docker["nodes"]:
        if not metric_util.is_highres_supported(node.gpu_series):
            continue

        samples = _scrape_n(node, n=10, interval=1.0)
        K8Helper.triage(environment, len(samples) >= 6,
                        f"TC-10: only {len(samples)}/10 scrapes on {node.ip_address}")

        metric_values: dict = {}
        for raw in samples:
            for mname, msamples in metric_util.parse_metric_data(raw).items():
                metric_values.setdefault(mname, [])
                metric_values[mname].extend(s["value"] for s in msamples)

        # Clock must be non-zero
        clock_ok = any(
            "clock" in mname.lower() and any(v > 0 for v in vals)
            for mname, vals in metric_values.items()
        )
        K8Helper.triage(environment, clock_ok,
                        f"TC-10: no non-zero clock metric on {node.ip_address}")

        # Persistent zeros check (soft) — tier metrics only, skip known-zero-at-idle (S2 S3)
        persistent_zeros = [
            mname for mname, vals in metric_values.items()
            if vals and all(v == 0.0 for v in vals)
            and (not tier_bases or mname.lower().replace("amd_", "") in tier_bases)
            and not metric_util.is_highres_known_zero(mname, node.gpu_series)
        ]
        if persistent_zeros:
            K8Helper.triage(environment, False,
                            f"TC-10 [{node.ip_address}]: {len(persistent_zeros)} tier metrics "
                            f"persistently zero: {persistent_zeros[:5]}")

        # Dump all scrapes and metric_values JSON to logdir (S5)
        for n_idx, raw in enumerate(samples):
            dump_path = os.path.join(environment.logdir, f"tc10_scrape_{n_idx}_{node.ip_address}.txt")
            metric_util.dump_metrics(raw, dump_path)
        mv_path = os.path.join(environment.logdir, f"tc10_metric_values_{node.ip_address}.json")
        with open(mv_path, "w") as _fp:
            json.dump({k: v for k, v in metric_values.items()}, _fp, indent=2)


        # Concurrent reader test
        concurrent_ok = []
        lock = threading.Lock()

        def _concurrent_scrape():
            for _ in range(5):
                raw = _scrape(node, retries=1)
                with lock:
                    concurrent_ok.append(raw is not None and len(raw) > 0)
                time.sleep(0.5)

        threads = [threading.Thread(target=_concurrent_scrape) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        K8Helper.triage(environment, len(concurrent_ok) == 15,
                        f"TC-10: only {len(concurrent_ok)}/15 concurrent reads completed on "
                        f"{node.ip_address} (threads may have timed out or raised)")
        failed_concurrent = sum(1 for r in concurrent_ok if not r)
        K8Helper.triage(environment, failed_concurrent == 0,
                        f"TC-10: {failed_concurrent}/15 concurrent reads failed on {node.ip_address}")

        Logger.info(f"TC-10 [{node.ip_address}]: persistent-zero and concurrent-reader checks passed")
        break  # Test on first capable node
