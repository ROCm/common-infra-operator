"""
test_runner_util.py — Test-runner and ECC injection utilities for GPU operator tests.

Consolidates metricsclient / ECC error injection APIs previously scattered
across k8_util.py and individual test files.  Provides:

- Low-level ECC injection via metricsclient  (k8_metrics_error, parse_metricsclient_output)
- GPU health polling                          (wait_for_gpu_health)
- High-level deterministic inject/restore    (inject_ecc_errors, restore_ecc_errors)

Why a separate module:
    ECC injection logic was previously inlined in each test with a random subset
    of ECC fields, leading to non-deterministic failures: on some GPU series
    (e.g. MI350P) the random subset skipped the fields the GPU operator monitors,
    so the GPU never became unhealthy.  This module centralises inject/restore
    with a deterministic full-field approach.

Backward compatibility:
    k8_util.py re-exports k8_metrics_error, parse_metricsclient_output, and
    wait_for_gpu_health as aliases so existing callers (test_driver_deviceplugin,
    test_exporter_debug, etc.) continue to work without changes.
"""

import json
import logging
import time

from . import k8_util

Logger = logging.getLogger("lib.test_runner_util")

# ---------------------------------------------------------------------------
# ECC injection constants
# ---------------------------------------------------------------------------

# Full set of uncorrectable ECC fields known across all supported GPU series.
# Using all fields with a fixed count ensures reliable unhealthy detection
# regardless of which subset the GPU operator monitors on a given GPU.
ECC_INJECT_FIELDS = [
    'GPU_ECC_UNCORRECT_SDMA',
    'GPU_ECC_UNCORRECT_GFX',
    'GPU_ECC_UNCORRECT_MMHUB',
    'GPU_ECC_UNCORRECT_ATHUB',
    'GPU_ECC_UNCORRECT_BIF',
    'GPU_ECC_UNCORRECT_HDP',
    'GPU_ECC_UNCORRECT_XGMI_WAFL',
    'GPU_ECC_UNCORRECT_DF',
    'GPU_ECC_UNCORRECT_SMN',
    'GPU_ECC_UNCORRECT_SEM',
    'GPU_ECC_UNCORRECT_MP0',
    'GPU_ECC_UNCORRECT_MP1',
    'GPU_ECC_UNCORRECT_FUSE',
    'GPU_ECC_UNCORRECT_UMC',
    'GPU_ECC_UNCORRECT_MCA',
    'GPU_ECC_UNCORRECT_VCN',
    'GPU_ECC_UNCORRECT_JPEG',
    'GPU_ECC_UNCORRECT_IH',
    'GPU_ECC_UNCORRECT_MPIO',
]

# Fixed count per field — deterministic, above the maximum threshold (10) that
# update_metrics_exporter_configmap can assign, ensuring the injection always
# triggers an unhealthy state regardless of the configured threshold values.
ECC_INJECT_COUNT = 11


# ---------------------------------------------------------------------------
# Low-level metricsclient API (moved from k8_util.py)
# ---------------------------------------------------------------------------

def k8_metrics_error(counts, error_list, namespace: str, gpu_id: str = "0") -> tuple:
    """Artificially set ECC error counts via metricsclient inside the
    metrics-exporter pod.

    Args:
        counts:     List of integer error counts, one per entry in error_list.
        error_list: List of ECC field name strings (e.g. ['GPU_ECC_UNCORRECT_GFX']).
        namespace:  Kubernetes namespace where metrics-exporter runs.
        gpu_id:     GPU index string to target (default ``"0"``).

    Returns:
        ``(ret_code, stdout, stderr)``
    """
    pod_name = k8_util.k8_get_pod_name("metrics-exporter", namespace)
    if not pod_name:
        return 1, "", f"metrics-exporter pod not found in namespace {namespace}"

    ecc = {"ID": gpu_id, "Fields": error_list, "Counts": counts}
    ecc_json = json.dumps(ecc)
    # Combine all metricsclient steps into one shell script so we use
    # exec_command_in_pod (which handles retries and stdout/stderr separation)
    # instead of calling the Kubernetes stream API directly.
    script = (
        f"metricsclient && "
        f"rm -f /tmp/ecc.json && "
        f"echo '{ecc_json}' > /tmp/ecc.json && "
        f"cat /tmp/ecc.json && "
        f"metricsclient --ecc-file-path /tmp/ecc.json"
    )
    Logger.info(f"Injecting ECC on GPU {gpu_id} via metricsclient on {pod_name}: {ecc_json}")
    ret_code, stdout, stderr = k8_util.exec_command_in_pod(
        namespace,
        ["sh", "-c", script],
        pod_name,
        container_name="metrics-exporter-container",
    )
    Logger.info(f"metricsclient response:\n{stdout}")
    if ret_code != 0:
        Logger.error(f"k8_metrics_error failed (rc={ret_code}): {stderr}")
    return ret_code, stdout, stderr


def parse_metricsclient_output(output: str) -> list:
    """Parse metricsclient table output into per-GPU health records.

    Input format::

        ID         UUID                                     Health     Associated Workload
        ------------------------------------------------
        0          e8ff75a0-0000-1000-80f8-7b2dc5cdf1d0     healthy    [...]
        1          66ff75a0-0000-1000-80e5-7c6b0e7e0fe3     unhealthy  []

    Returns:
        List of dicts: ``[{"id": "0", "uuid": "...", "health": "healthy"}, ...]``
    """
    results = []
    if not output:
        return results
    for line in output.strip().splitlines():
        line = line.strip()
        if not line or line.startswith("ID") or line.startswith("-"):
            continue
        parts = line.split()
        if len(parts) >= 3:
            results.append({
                "id": parts[0],
                "uuid": parts[1],
                "health": parts[2],
            })
    return results


def wait_for_gpu_health(namespace: str, gpu_id: str, expected_health: str,
                        max_attempts: int = 10, interval: int = 60) -> bool:
    """Poll metricsclient until a specific GPU reaches the expected health state.

    Args:
        namespace:       Kubernetes namespace where metrics-exporter runs.
        gpu_id:          GPU ID string to check (e.g. ``"0"``).
        expected_health: Expected value — ``"healthy"`` or ``"unhealthy"``.
        max_attempts:    Maximum number of polling attempts.
        interval:        Seconds to sleep between attempts.

    Returns:
        ``True`` if the GPU reached the expected health state; ``False`` on timeout.
    """
    for attempt in range(1, max_attempts + 1):
        pod_name = k8_util.k8_get_pod_name("metrics-exporter", namespace)
        if pod_name is None:
            Logger.warning(
                f"wait_for_gpu_health: metrics-exporter pod not found "
                f"(attempt {attempt}/{max_attempts})"
            )
            time.sleep(interval)
            continue
        ret_code, resp_stdout, resp_stderr = k8_util.exec_command_in_pod(
            namespace, ["metricsclient"], pod_name
        )
        if ret_code != 0 or not resp_stdout:
            Logger.warning(
                f"wait_for_gpu_health: metricsclient failed "
                f"(attempt {attempt}/{max_attempts}, rc={ret_code}): {resp_stderr}"
            )
            time.sleep(interval)
            continue
        gpu_records = parse_metricsclient_output(resp_stdout)
        Logger.info(f"wait_for_gpu_health: attempt {attempt}/{max_attempts}, records: {gpu_records}")
        for gpu in gpu_records:
            if gpu["id"] == gpu_id:
                if gpu["health"] == expected_health:
                    Logger.info(
                        f"wait_for_gpu_health: GPU {gpu_id} reached "
                        f"'{expected_health}' on attempt {attempt}"
                    )
                    return True
                Logger.info(
                    f"wait_for_gpu_health: GPU {gpu_id} is '{gpu['health']}', "
                    f"waiting for '{expected_health}'"
                )
                break
        else:
            Logger.warning(f"wait_for_gpu_health: GPU {gpu_id} not found in output")
        time.sleep(interval)
    Logger.error(
        f"wait_for_gpu_health: GPU {gpu_id} did not reach '{expected_health}' "
        f"after {max_attempts} attempts"
    )
    return False


# ---------------------------------------------------------------------------
# High-level deterministic ECC inject / restore
# ---------------------------------------------------------------------------

def inject_ecc_errors(namespace: str, gpu_id: str = "0") -> tuple:
    """Inject fake ECC errors on a GPU to reliably trigger unhealthy state.

    Uses the full set of known uncorrectable ECC fields (:data:`ECC_INJECT_FIELDS`)
    with a fixed count (:data:`ECC_INJECT_COUNT`), replacing the previous per-test
    random subset selection which was non-deterministic and could miss fields
    monitored by the GPU operator on certain GPU series (e.g. MI350P with only
    ``GPU_ECC_UNCORRECT_GFX`` + ``GPU_ECC_UNCORRECT_VCN`` not triggering unhealthy).

    Args:
        namespace: GPU operator namespace (e.g. ``kube-amd-gpu``, ``openshift-amd-gpu``).
        gpu_id:    GPU index string to inject errors on (default ``"0"``).

    Returns:
        ``(ret_code, stdout, stderr)`` from :func:`k8_metrics_error`.
    """
    counts = [ECC_INJECT_COUNT] * len(ECC_INJECT_FIELDS)
    Logger.info(
        f"Injecting ECC errors on GPU {gpu_id}: "
        f"{len(ECC_INJECT_FIELDS)} fields × count={ECC_INJECT_COUNT}"
    )
    return k8_metrics_error(counts, ECC_INJECT_FIELDS, namespace, gpu_id=gpu_id)


def restore_ecc_errors(namespace: str, gpu_id: str = "0") -> tuple:
    """Clear injected ECC errors on a GPU, restoring healthy state.

    Zeroes all fields from :data:`ECC_INJECT_FIELDS` regardless of which
    subset was active, ensuring a clean slate for subsequent tests.

    Args:
        namespace: GPU operator namespace (e.g. ``kube-amd-gpu``, ``openshift-amd-gpu``).
        gpu_id:    GPU index string to restore (default ``"0"``).

    Returns:
        ``(ret_code, stdout, stderr)`` from :func:`k8_metrics_error`.
    """
    counts = [0] * len(ECC_INJECT_FIELDS)
    Logger.info(
        f"Restoring ECC errors on GPU {gpu_id}: "
        f"zeroing {len(ECC_INJECT_FIELDS)} fields"
    )
    return k8_metrics_error(counts, ECC_INJECT_FIELDS, namespace, gpu_id=gpu_id)
