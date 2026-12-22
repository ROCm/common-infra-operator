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
AutoPartition endurance test: claims, workloads and layout changes for many hours.

Skipped unless DRA_ENDURANCE_HOURS is set, so no regular run can start it by accident, and
skipped without a node that has eight or more partition-capable GPUs; the job picks the
testbed. The gate is on for the whole module, applied by the install fixture.

This module must never run on a node where Device Config Manager is deployed: both
change the GPU partition layout and would fight over it.
"""

import itertools
import json
import math
import os
import re
import statistics
import time
import types
import logging
import pytest
import lib.amdgpu as amdgpu_util
import lib.common as common
import lib.dra_util as dra_util
import lib.k8_util as k8_util
import lib.dra_autopartition_util as autopartition_util
from lib.util import K8Helper

Logger = logging.getLogger("k8.dra-driver.test_dra_autopartition_endurance")

pytestmark = pytest.mark.dra_gate("AutoPartition")

ENDURANCE_HOURS_ENV = "DRA_ENDURANCE_HOURS"

# Chart value that turns the AutoPartition gate on
GATE_VALUE_KEY = "featureGates.AutoPartition"


@pytest.fixture(autouse=True, scope="module")
def endurance_node(gpu_cluster, environment):
    """Skip the module unless an endurance run was asked for and this cluster can run it,
    and return the node to run on.

    Module scope matters: it runs before the install fixture, so a cluster that cannot
    run the endurance test never has the gate turned on and the driver restarted for nothing.
    """
    if not os.environ.get(ENDURANCE_HOURS_ENV, "").strip():
        pytest.skip(f"Set {ENDURANCE_HOURS_ENV} to the number of hours to run the endurance test")
    if environment.deployment_mode != "k8":
        pytest.skip(f"Skipping the endurance test for {environment.deployment_mode} deployment")

    dra_available, error_msg, _ = dra_util.check_dra_api_available()
    if not dra_available:
        pytest.skip(f"DRA API not available: {error_msg}")

    autopartition_util.skip_if_device_config_manager_deployed(environment)

    # One GPU for PyTorch, two for busybox, up to four for the multi-device claim and one spare
    min_gpus = 8
    node = next(
        (
            n for n in gpu_cluster.cluster_nodes
            if n.is_gpu_node() and (n.num_physical_gpus or n.num_gpus) >= min_gpus
            and amdgpu_util.get_gpu_features_by_series(n.gpu_series).get("partition_profiles")
        ),
        None,
    )
    if node is None:
        pytest.skip(f"The endurance test needs a node with {min_gpus} or more partition-capable GPUs")
    return node


@pytest.fixture(scope="module")
def autopartition_install(
    request,
    gpu_cluster,
    images,
    dra_driver_install,
    dra_driver_release_name,
    dra_driver_namespace,
    environment,
    dra_driver_base_values,
):
    """Upgrade the installed DRA driver with the AutoPartition gate on.

    Partition state is reset and the chart defaults restored on teardown, including when
    setup fails partway.
    """
    node_names = [
        node.host_name for node in gpu_cluster.cluster_nodes if node.is_gpu_node()
    ]

    def set_gate(values):
        merged = {**dra_driver_base_values, **values}
        applied, detail = dra_util.upgrade_dra_driver_release(
            gpu_cluster, environment, images, dra_driver_release_name, dra_driver_namespace, merged
        )
        if not applied:
            Logger.error(f"Failed to set {values or 'the chart defaults'}: {detail}")
        return applied, detail

    # Registered before the gate is applied, so a failed upgrade still restores the chart
    request.addfinalizer(lambda: set_gate({}))

    applied, detail = set_gate({GATE_VALUE_KEY: "true"})
    K8Helper.triage(
        environment, applied, f"DRA driver not ready with AutoPartition on: {detail}"
    )

    # Runs before the chart is restored, while the gate is still on
    request.addfinalizer(
        lambda: dra_util.reset_auto_partition_state(gpu_cluster, dra_driver_namespace, environment)
    )

    def devices_published():
        missing = [
            name
            for name in node_names
            if not dra_util.get_amd_gpu_devices_from_slices(node_name=name)
        ]
        return not missing, f"no devices published on: {missing}"

    published, detail = dra_util.wait_until(
        devices_published, "AutoPartition devices published on every GPU node"
    )
    K8Helper.triage(environment, published, f"After enabling AutoPartition, {detail}")

    # Whole GPUs are published with the gate off too, so a chart that ignored the value
    # would pass the wait above
    enabled, detail = dra_util.wait_until(
        lambda: (
            dra_util.is_auto_partition_enabled(),
            "no published device carries computePartition",
        ),
        "AutoPartition devices carry computePartition",
    )
    K8Helper.triage(
        environment, enabled, f"AutoPartition is not in effect after the upgrade: {detail}"
    )

    # Put right any layout a run killed before its finalizers left behind
    dra_util.reset_auto_partition_state(gpu_cluster, dra_driver_namespace, environment)

    return types.SimpleNamespace(set_gate=set_gate)


@pytest.fixture(autouse=True)
def start_state(autopartition_install, gpu_cluster, environment):
    """Fail the test before it runs when an earlier run left the cluster in a state it
    cannot start from"""
    autopartition_util.check_start_state(environment, gpu_cluster)


def test_dra_autopartition_endurance(
    request, autopartition_install, endurance_node, gpu_cluster, dra_driver_namespace, environment
):
    """
    Run AutoPartition on a node with eight or more partition-capable GPUs for
    DRA_ENDURANCE_HOURS hours.

    Runs epochs of 15, 30 and 15 minutes in turn, shifting each round so every memory mode
    gets each length. Each epoch uses one memory
    mode, rotating through those the model supports; every third epoch stays in the previous
    mode, so a claim that needs no reload is covered too. An epoch holds a PyTorch workload on one GPU,
    a busybox Pod on each of two more, and a claim for 2 or 4 devices. Half way through,
    the two busybox Pods are released and claimed again in another compute layout, and for
    the rest of the epoch a spare GPU takes short claims in turn. The memory mode changes
    only between epochs, which reloads amdgpu.

    Each epoch verifies:
      1. Every Pod reaches Running, and the node reports each GPU in the layout claimed
      2. The claim for 2 or 4 devices is given that many devices in the layout asked for
      3. Every Pod stays Running, checked every five minutes
      4. The PyTorch Pod's iteration count keeps rising over the last five minutes of the epoch
      5. amdgpu is reloaded when the memory mode changed from the last epoch, and not otherwise
      6. After everything is released, no claim is allocated, no device carries a taint,
         the node publishes the same devices as before the run, and the number of
         ResourceClaims is the same

    One line per epoch is added to dra_endurance_epochs.jsonl in the log directory. It records
    how long the Pods took to start, the plugin's memory and restart counts, the number of
    ResourceSlices, and new amdgpu errors in dmesg. The first failed check stops the run.

    When the run ends, the Pod start time (with and without a reload) and the plugin's memory in
    the last third of the run must not be more than 100 percent above the first third,
    compared by median. The restart counts and dmesg errors are recorded only.

    Fixtures:
        autopartition_install: DRA driver installed with the AutoPartition gate on
        endurance_node: The node to run on, chosen from the testbed node list
        gpu_cluster: Testbed node list, used to read each GPU's partition modes
        dra_driver_namespace: Namespace the driver, the claims and the Pods run in

    Expected outcome:
        Every epoch passes and the node ends back in SPX with NPS1
    """
    hours = float(os.environ[ENDURANCE_HOURS_ENV])
    K8Helper.triage(
        environment,
        math.isfinite(hours) and hours > 0,
        f"{ENDURANCE_HOURS_ENV} must be a number of hours above zero, got {hours}",
    )
    epoch_minutes = (15, 30, 15)
    max_growth_percent = 100

    target_node, series = endurance_node.host_name, endurance_node.gpu_series
    profiles = {
        profile.upper()
        for profile in amdgpu_util.get_gpu_features_by_series(series).get("partition_profiles", [])
    }

    computes_by_memory = {}
    for profile in sorted(profiles):
        compute, memory = profile.split("_")
        computes_by_memory.setdefault(memory, []).append(compute)
    memory_modes = [memory for memory in ("NPS1", "NPS4", "NPS2") if memory in computes_by_memory]
    K8Helper.triage(environment, bool(memory_modes), f"{series} lists no partition profiles")

    gpus = sorted(autopartition_util.devices_by_gpu(target_node))
    hardware_gpus = endurance_node.num_physical_gpus or endurance_node.num_gpus
    K8Helper.triage(
        environment, len(gpus) == hardware_gpus,
        f"{target_node} advertises {len(gpus)} GPU(s), the node has {hardware_gpus}"
    )
    baseline_devices = sorted(
        device["name"] for device in dra_util.get_amd_gpu_devices_from_slices(node_name=target_node)
    )

    def plugin_restarts():
        ret_code, plugin_pods = k8_util.k8_get_pods(
            dra_driver_namespace, node_name=target_node, pod_name_pattern="dra-driver"
        )
        K8Helper.triage(
            environment, ret_code == 0, f"Failed to read the DRA driver Pod on {target_node}"
        )
        return {
            pod["metadata"]["name"]: sum(
                status.get("restart_count", 0)
                for status in pod.get("status", {}).get("container_statuses") or []
            )
            for pod in plugin_pods or []
        }

    pods, claims = [], []
    request.addfinalizer(lambda: dra_util.reset_auto_partition_state(gpu_cluster, dra_driver_namespace, environment))
    request.addfinalizer(
        lambda: dra_util.cleanup_pods_and_claims(dra_driver_namespace, pod_names=list(pods), claim_names=list(claims))
    )

    def start(name, selector, count=1, image=dra_util.TEST_POD_IMAGE, command=None):
        claim_name = f"{name}-claim"
        ret_code, _, ret_stderr = dra_util.create_resource_claim(
            claim_name, dra_driver_namespace, dra_util.DEVICE_CLASS_NAME, device_count=count, selectors=[selector]
        )
        K8Helper.triage(environment, ret_code == 0, f"Failed to create {claim_name}: {ret_stderr}")
        claims.append(claim_name)
        ret_code, _, ret_stderr = dra_util.create_pod_with_resource_claim(
            name, dra_driver_namespace, claim_name, image=image, command=command,
            node_selector={"kubernetes.io/hostname": target_node},
        )
        K8Helper.triage(environment, ret_code == 0, f"Failed to create {name}: {ret_stderr}")
        pods.append(name)

    def layout_for(memory, offset):
        computes = computes_by_memory[memory]
        return f"{computes[offset % len(computes)]}_{memory}"

    def pinned(layout, gpu):
        device = autopartition_util.device_for_layout(target_node, layout, pci_address=gpu)
        K8Helper.triage(
            environment, device is not None, f"{target_node} publishes no {layout} device on GPU {gpu}"
        )
        return autopartition_util.pinned_layout_selector(device)

    def wait_running(names, what):
        failed_pods = k8_util.k8_check_pod_running(
            dra_driver_namespace, [common.PodInfo(name, 1, 1) for name in names], sleep_time=10, total_attempts=90
        )
        K8Helper.triage(environment, not failed_pods, f"{what} did not reach Running - {failed_pods}")

    def check_layouts(expected, what):
        node_modes = dra_util.read_gpu_partition_modes(gpu_cluster, target_node)
        wrong = {
            gpu: node_modes.get(gpu) for gpu, layout in expected.items()
            if "_".join(node_modes.get(gpu) or ()) != layout
        }
        K8Helper.triage(
            environment, not wrong, f"{what}: {target_node} reports {wrong}, expected {expected}"
        )

    def check_running():
        ret_code, node_pods = k8_util.k8_get_pods(dra_driver_namespace, node_name=target_node)
        K8Helper.triage(environment, ret_code == 0, f"Failed to read Pods on {target_node}")
        phases = {pod["metadata"]["name"]: pod.get("status", {}).get("phase") for pod in node_pods or []}
        not_running = {name: phases.get(name) for name in pods if phases.get(name) != "Running"}
        K8Helper.triage(environment, not not_running, f"Pod(s) left Running during the endurance run: {not_running}")

    def hold(seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            time.sleep(min(300, max(end - time.monotonic(), 0)))
            check_running()

    def node_stats():
        # Plugin memory, amdgpu errors and the amdgpu load time, in one node command
        script = (
            "ps -eo rss=,args= | grep -i '[k]ubeletplugin' | awk '{c += 1; s += $1} END {print c + 0, s + 0}'; "
            "echo ---; dmesg --level=err,crit,alert,emerg | grep -i amdgpu; "
            "echo ===; stat -c '%n %Z' /sys/module/amdgpu /sys/module/amdgpu/initstate; true"
        )
        result = k8_util.run_command_on_node(gpu_cluster, target_node, ["sh", "-c", script])
        K8Helper.triage(
            environment,
            bool(result) and result[0] == 0 and "---" in (result[1] or "") and "===" in (result[1] or ""),
            f"Could not read the plugin memory, dmesg and amdgpu load time on {target_node}: {result}",
        )
        rss, _, rest = result[1].partition("---")
        dmesg, _, load_times = rest.partition("===")
        errors = [line for line in dmesg.splitlines() if line.strip()]
        load_times = tuple(int(time_) for time_ in re.findall(r"(\d+)\s*$", load_times, re.MULTILINE))
        K8Helper.triage(
            environment, len(load_times) == 2, f"The amdgpu load time on {target_node} could not be read: {result}"
        )
        matched, rss_kib = (int(value) for value in rss.split()[:2])
        if not matched:
            Logger.warning(f"No kubeletplugin process found on {target_node}, so the plugin memory is not recorded")
        return {
            "plugin_rss_kib": rss_kib if matched else None,
            "amdgpu_errors": len(errors),
            "amdgpu_error_tail": errors[-3:],
            "amdgpu_load_times": load_times,
            "slices": sum(
                1 for slice_obj in dra_util.get_resource_slices() or []
                if slice_obj.get("spec", {}).get("driver") == dra_util.DRIVER_NAME
                and slice_obj.get("spec", {}).get("nodeName") == target_node
            ),
            "claims": len(dra_util.list_resource_claims(dra_driver_namespace) or []),
        }

    # Throughput the GPU is doing, printed once a minute so the log shows it kept working
    gemm = (
        "import time, torch\n"
        "a = torch.randn((4096, 4096), device='cuda:0')\n"
        "b = torch.randn((4096, 4096), device='cuda:0')\n"
        "n, last = 0, time.time()\n"
        "while True:\n"
        "    torch.sin(torch.mm(a, b))\n"
        "    torch.cuda.synchronize()\n"
        "    n += 1\n"
        "    if time.time() - last >= 60:\n"
        "        print(f'iterations {n}', flush=True)\n"
        "        last = time.time()\n"
    )
    with open(os.path.join(os.path.dirname(dra_util.__file__), "files", "workload-specs.json")) as specs:
        pytorch_image = next(
            workload["spec"]["spec"]["containers"][0]["image"]
            for workload in json.load(specs)["workload-specs"]
            if workload["workload-type"] == "rocm-pytorch-gemm-stress"
        )
    driver = f'device.attributes["{dra_util.DRIVER_NAME}"]'
    results_file = os.path.join(environment.logdir, "dra_endurance_epochs.jsonl")
    baseline_restarts = plugin_restarts()
    baseline_stats = node_stats()
    K8Helper.triage(
        environment,
        baseline_stats["plugin_rss_kib"] is not None,
        f"No kubeletplugin process found on {target_node}, so the plugin memory cannot be measured",
    )
    # The start-state check leaves every GPU in NPS1
    previous_memory, previous_stats = "NPS1", baseline_stats

    rows = []
    run_end = time.monotonic() + hours * 3600
    epoch = 0
    while time.monotonic() < run_end:
        minutes = epoch_minutes[(epoch + epoch // len(memory_modes)) % len(epoch_minutes)]
        memory = memory_modes[(epoch - epoch // 3) % len(memory_modes)]
        prefix = f"endurance-e{epoch:03d}"
        started = time.time()
        main_gpu, fill_gpus = gpus[epoch % len(gpus)], [gpus[(epoch + 1) % len(gpus)], gpus[(epoch + 2) % len(gpus)]]
        turns = itertools.count(epoch)
        main_layout = layout_for(memory, next(turns))
        fillers = {gpu: layout_for(memory, next(turns)) for gpu in fill_gpus}
        multi_layout, multi_count = layout_for(memory, next(turns)), min((2, 4)[epoch % 2], len(gpus) - 4)
        Logger.info(
            f"Endurance epoch {epoch}: {minutes} min in {memory}, PyTorch on {main_layout}, "
            f"{multi_count} x {multi_layout} in one claim"
        )

        start_clock = time.monotonic()
        start(f"{prefix}-main", pinned(main_layout, main_gpu), image=pytorch_image,
              command=["python3", "-c", gemm])
        for index, gpu in enumerate(fill_gpus):
            start(f"{prefix}-fill{index}", pinned(fillers[gpu], gpu))
        compute, _ = multi_layout.lower().split("_")
        start(
            f"{prefix}-multi",
            f'{driver}.computePartition == "{compute}" && {driver}.memoryPartition == "{memory.lower()}"'
            + "".join(f' && {driver}.pciAddr != "{gpu}"' for gpu in (main_gpu, *fill_gpus)),
            count=multi_count,
        )
        wait_running(list(pods), f"Epoch {epoch} Pods")
        start_seconds = round(time.monotonic() - start_clock, 1)
        check_layouts({main_gpu: main_layout, **fillers}, f"Epoch {epoch} start")
        given = autopartition_util.read_claim_devices(f"{prefix}-multi-claim", dra_driver_namespace, environment)
        K8Helper.triage(
            environment,
            len(given) == multi_count
            and all(autopartition_util.device_layout({"name": name}) == multi_layout for name in given),
            f"Epoch {epoch}: the claim for {multi_count} {multi_layout} devices was given {sorted(given)}",
        )

        epoch_end = time.monotonic() + minutes * 60
        hold(minutes * 30)

        # Release the busybox Pods and claim the same GPUs in another compute layout
        reclaim_clock = time.monotonic()
        old_fillers = [name for name in pods if "-fill" in name]
        dra_util.cleanup_pods_and_claims(
            dra_driver_namespace, pod_names=old_fillers, claim_names=[f"{name}-claim" for name in old_fillers]
        )
        pods[:] = [name for name in pods if name not in old_fillers]
        claims[:] = [name for name in claims if name[:-len("-claim")] not in old_fillers]
        fillers = {
            gpu: layout_for(memory, computes_by_memory[memory].index(layout.split("_")[0]) + 1)
            for gpu, layout in fillers.items()
        }
        new_pods = []
        for index, gpu in enumerate(fill_gpus):
            start(f"{prefix}-fill{index}b", pinned(fillers[gpu], gpu))
            new_pods.append(f"{prefix}-fill{index}b")
        wait_running(new_pods, f"Epoch {epoch} reclaimed Pods")
        reclaim_seconds = round(time.monotonic() - reclaim_clock, 1)
        check_layouts({main_gpu: main_layout, **fillers}, f"Epoch {epoch} after reclaim")

        # A GPU none of the claims above holds takes short claims in turn for the rest of the epoch
        published = {
            device["name"]: device
            for device in dra_util.get_amd_gpu_devices_from_slices(node_name=target_node)
        }
        busy_gpus = {main_gpu, *fill_gpus} | {
            dra_util.get_device_pci_address(published[name]) for name in given if name in published
        }
        spare = [gpu for gpu in gpus if gpu not in busy_gpus]
        burst_seconds = []
        if spare:
            while time.monotonic() < epoch_end:
                burst_name = f"{prefix}-burst{len(burst_seconds):03d}"
                burst_layout = layout_for(memory, next(turns))
                burst_clock = time.monotonic()
                start(burst_name, pinned(burst_layout, spare[0]))
                wait_running([burst_name], f"Epoch {epoch} burst Pod {burst_name}")
                # Once per epoch, since each read starts a Pod on the node
                if not burst_seconds:
                    check_layouts({spare[0]: burst_layout}, f"Epoch {epoch} burst")
                dra_util.cleanup_pods_and_claims(
                    dra_driver_namespace, pod_names=[burst_name], claim_names=[f"{burst_name}-claim"]
                )
                pods.remove(burst_name)
                claims.remove(f"{burst_name}-claim")
                check_running()
                burst_seconds.append(round(time.monotonic() - burst_clock, 1))
        else:
            hold(max(epoch_end - time.monotonic(), 0))
        ret_code, main_log, _ = k8_util.k8_get_pod_logs(
            f"{prefix}-main", dra_driver_namespace, since="300s"
        )
        progress = [int(n) for n in re.findall(r"iterations (\d+)", main_log or "")]
        K8Helper.triage(
            environment,
            ret_code == 0 and len(progress) >= 2 and progress[-1] > progress[0],
            f"Epoch {epoch}: the PyTorch Pod on {main_gpu} logged {progress} in the last five minutes, "
            f"expected iteration counts that keep rising",
        )

        dra_util.cleanup_pods_and_claims(dra_driver_namespace, pod_names=list(pods), claim_names=list(claims))
        pods.clear()
        claims.clear()
        released, detail = dra_util.wait_for_resource_claims_released(dra_driver_namespace)
        K8Helper.triage(environment, released, f"Epoch {epoch}: claims not released - {detail}")
        cleared, detail = dra_util.wait_for_device_taints_cleared(target_node)
        K8Helper.triage(environment, cleared, f"Epoch {epoch}: device taints not cleared - {detail}")
        held = dra_util.nodes_holding_allocated_claims(dra_driver_namespace)
        K8Helper.triage(environment, not held, f"Epoch {epoch}: claims still allocated on {held}")
        devices_now = sorted(
            device["name"] for device in dra_util.get_amd_gpu_devices_from_slices(node_name=target_node)
        )
        K8Helper.triage(
            environment,
            devices_now == baseline_devices,
            f"Epoch {epoch}: {target_node} publishes {len(devices_now)} devices, "
            f"{len(baseline_devices)} before the run",
        )

        stats = node_stats()
        K8Helper.triage(
            environment,
            stats["claims"] == baseline_stats["claims"],
            f"Epoch {epoch}: {stats['claims']} ResourceClaims in {dra_driver_namespace}, "
            f"{baseline_stats['claims']} before the run",
        )

        reloaded = stats["amdgpu_load_times"] != previous_stats["amdgpu_load_times"]
        K8Helper.triage(
            environment,
            reloaded == (memory != previous_memory),
            f"Epoch {epoch}: amdgpu {'was reloaded' if reloaded else 'was not reloaded'} with the memory mode "
            f"going from {previous_memory} to {memory}; it should reload only when the memory mode changes",
        )

        restarts = plugin_restarts()
        new_errors = max(stats["amdgpu_errors"] - previous_stats["amdgpu_errors"], 0)
        if new_errors:
            Logger.warning(
                f"Epoch {epoch}: {new_errors} new amdgpu error(s) in dmesg, last: {stats['amdgpu_error_tail']}"
            )
        rows.append({
            "epoch": epoch, "minutes": minutes, "memory": memory, "amdgpu_reloaded": reloaded,
            "main": main_layout,
            "multi": f"{multi_count}x{multi_layout}", "reclaimed": fillers,
            "iterations": progress[-1], "started": started, "ended": time.time(),
            "start_seconds": start_seconds, "reclaim_seconds": reclaim_seconds,
            "burst_cycles": len(burst_seconds), "burst_max_seconds": max(burst_seconds, default=0),
            "plugin_rss_kib": stats["plugin_rss_kib"], "plugin_rss_kib_at_start": baseline_stats["plugin_rss_kib"],
            "slices": stats["slices"], "claims": stats["claims"],
            "amdgpu_errors_new": new_errors, "amdgpu_error_tail": stats["amdgpu_error_tail"],
            "plugin_restarts": restarts, "plugin_restarts_at_start": baseline_restarts,
        })
        with open(results_file, "a") as results:
            results.write(json.dumps(rows[-1]) + "\n")
        Logger.info(
            f"✓ Endurance epoch {epoch} done, {progress[-1]} iterations, started in {start_seconds}s, "
            f"{len(burst_seconds)} burst claims, plugin restarts {restarts}"
        )
        previous_memory, previous_stats = memory, stats
        epoch += 1

    # How far the last third of the run is above the first, in the median
    def growth(values):
        third = len(values) // 3
        first, last = statistics.median(values[:third]), statistics.median(values[-third:])
        return round((last - first) / first * 100) if first else 0

    # Epochs that reloaded start slower, and the first one pulls the image, so each is compared with its own kind
    readings = {
        "Pod start time with a reload": [row["start_seconds"] for row in rows if row["amdgpu_reloaded"]],
        "Pod start time without a reload": [row["start_seconds"] for row in rows[1:] if not row["amdgpu_reloaded"]],
        "plugin memory": [row["plugin_rss_kib"] for row in rows if row["plugin_rss_kib"]],
    }
    grown = {}
    for name, values in readings.items():
        if len(values) < 6:
            Logger.info(f"Only {len(values)} reading(s) of the {name}, too few to compare the start with the end")
        else:
            grown[name] = growth(values)
    K8Helper.triage(
        environment,
        all(percent <= max_growth_percent for percent in grown.values()),
        f"Growth from the first third of the run to the last, in percent: {grown}; "
        f"the limit is {max_growth_percent}",
    )
    Logger.info(
        f"✓ Endurance test ran {epoch} epochs on {target_node} over {hours} hour(s), growth in percent {grown}"
    )
