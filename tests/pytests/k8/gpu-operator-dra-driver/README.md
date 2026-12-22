# DRA Driver Test Suite

This directory contains pytest-based test suites for validating the AMD GPU DRA (Dynamic Resource Allocation) driver on Kubernetes.

## Overview

The DRA driver test suite validates:

- DRA driver installation via Helm chart
- Device discovery and advertisement
- GPU attributes and metadata
- Hardware correlation and accuracy
- Cleanup and uninstallation

## Prerequisites

- Kubernetes 1.32+ (DRA API v1beta1 with feature gate enabled)
- Kubernetes 1.34+ (DRA API v1 - GA, enabled by default)
- GPU operator installed and running
- AMDGPU driver loaded on cluster nodes
- AMD GPUs available on at least one node

## Test Files

### test_dra_driver_install.py

Installation, validation, and cleanup tests.

**Tests (3):**

1. **test_dra_driver_install**
   - **Purpose**: Validate DRA driver Helm chart installation
   - **Validates**:
     - Helm release is deployed successfully
     - DRA driver namespace exists
     - DRA driver pods are running
     - Pod logs have no critical errors
   - **Fixtures**: `dra_driver_install`
   - **kubectl equivalents**:
     - `kubectl get namespaces`
     - `kubectl get pods -n kube-amd-gpu-dra`
     - `kubectl logs <pod-name> -n kube-amd-gpu-dra`

2. **test_dra_driver_gpu_node_labels**
   - **Purpose**: Validate GPU nodes have proper DRA-related labels
   - **Validates**:
     - Nodes have `feature.node.kubernetes.io/amd-gpu=true` label
   - **Fixtures**: `dra_driver_install`
   - **kubectl equivalents**:
     - `kubectl get nodes -l feature.node.kubernetes.io/amd-gpu=true`

3. **test_dra_driver_uninstall**
   - **Purpose**: Test DRA driver uninstallation and verify cleanup
   - **Validates**:
     - Helm chart can be uninstalled successfully
     - All DRA driver pods are terminated
     - DeviceClass `gpu.amd.com` is deleted
     - **Then reinstalls DRA driver** for test isolation
   - **Fixtures**: `dra_driver_install`, `images`, `dra_api_version`
   - **kubectl equivalents**:
     - `helm uninstall <release> -n <namespace>`
     - `kubectl get pods -n kube-amd-gpu-dra`
     - `kubectl get deviceclasses.resource.k8s.io`
   - **Note**: This test ensures other tests can run in any order by reinstalling after validation

### test_dra_driver_attributes.py

Device attribute validation and hardware correlation tests.

**Tests (3):**

1. **test_dra_driver_device_attributes**
   - **Purpose**: Validate DRA driver advertises all required device attributes
   - **Validates**:
     - ResourceSlices are created and populated
     - Each GPU device has required attributes:
       - `type` (e.g., "amdgpu")
       - `pciAddr` (PCI address)
       - `drmCardIndex` (DRM card index)
       - `numCUs` (compute units)
       - `numSIMDs` (SIMD units)
       - `devName` (device name/codename)
       - `uuid` (unique device ID)
       - `vram` (VRAM size in bytes)
       - Additional model-specific attributes
   - **Reference**: [DRA Driver Attributes Documentation](https://github.com/ROCm/k8s-gpu-dra-driver/blob/main/docs/driver-attributes.md)
   - **Fixtures**: `dra_driver_install`
   - **kubectl equivalents**:
     - `kubectl get resourceslices.resource.k8s.io`
     - `kubectl get resourceslices -o yaml`

2. **test_dra_gpu_count_matches_hardware**
   - **Purpose**: Verify DRA advertises the same number of GPUs as detected by hardware
   - **Validates**:
     - DRA device count matches hardware lspci/sysfs detection
     - Per-node validation (all nodes checked)
     - Type filtering (only "amdgpu" type devices counted)
   - **Fixtures**: `dra_driver_install`, `gpu_hardware_info`
   - **Hardware detection**: Uses pod to run `lspci` and read `/sys/class/drm`

3. **test_dra_devices_match_hardware**
   - **Purpose**: Deep validation that DRA attributes match actual hardware per GPU
   - **Validates** (per GPU, using PCI address as key):
     - `pciAddr` matches hardware PCI address
     - `drmCardIndex` matches hardware DRM card index
     - `numCUs` matches hardware compute units
     - `devName` matches hardware device name
     - `uuid` matches hardware UUID
     - `vram` matches hardware VRAM size
     - Partition attributes match (if partitioned)
   - **Fixtures**: `dra_driver_install`, `gpu_hardware_info`
   - **Approach**: Detailed per-GPU comparison, reports exact mismatches
   - **Hardware detection**: Collects data from sysfs, DRM, and lspci

### test_dra_autopartition.py

AutoPartition feature gate tests, with the gate turned on through the Helm chart.

The `autopartition_install` fixture upgrades the installed release in place with
`featureGates.AutoPartition=true` (`helm upgrade --reset-values`, no uninstall) and
waits for the plugin rollout, for every GPU node to publish devices, and for a published
device to carry `computePartition`, which shows the gate took effect. It then puts right
any layout a killed earlier run left behind. Every test starts from a checked state: the
gate on, no GPU node cordoned or tainted `dra-teardown-failed`, and every GPU in SPX_NPS1,
so one test's failed cleanup shows up as a clear failure and not a misleading one in the
next. On teardown it resets the partition state, then upgrades again with no values to
restore the chart defaults. The module is skipped when Device Config Manager is deployed,
because both change the GPU partition layout and must not share a node, and when no GPU
series on the cluster can be partitioned.

**Tests (13):**

1. **test_dra_autopartition_advertises_partition_devices**
   - **Purpose**: A partition-capable GPU is advertised once per layout its model supports
   - **Validates**: device count per GPU, supported compute and memory modes, required
     attributes, one `gpu-<index>-mutex` counter set per GPU

2. **test_dra_autopartition_gate_off**
   - **Purpose**: Turning the gate off leaves a node with whole GPUs working
   - **Validates**: one device per GPU again, `extendedResourceName` back on
     `gpu.amd.com`, `gpu.amd.com-spx` gone, an `amd.com/gpu` request served
   - **Known issue**: xfail while the `amd.com/gpu` Pod stays Pending after the upgrade

3. **test_dra_autopartition_gate_off_recreate_class**
   - **Purpose**: The same flow with the `gpu.amd.com` DeviceClass recreated after the gate is off
   - **Validates**: the `amd.com/gpu` Pod reaches Running

4. **test_dra_autopartition_spx_device_class**
   - **Purpose**: With the gate on, `gpu.amd.com-spx` carries the extended resource name
   - **Validates**: `gpu.amd.com-spx` carries `extendedResourceName` and `gpu.amd.com`
     does not, the claim generated for the Pod names `gpu.amd.com-spx`, and the device it
     is given is a whole GPU in SPX

5. **test_dra_autopartition_claim_repartitions_gpu**
   - **Purpose**: A claim repartitions the GPU, and the layout is shared up to its count
   - **Validates**: the claim is allocated and reserved and its Pod runs, the node and
     `amd-smi` in the container report the claimed layout, as many Pods as the published
     partition count run on that one GPU, the next Pod is not given a slice of it, and a
     GPU with no sysfs `product_name` is published under the amd-smi market name
   - **Parametrized**: one cpx and one dpx layout, as the model supports

6. **test_dra_autopartition_whole_gpu_request_refused**
   - **Purpose**: An `amd.com/gpu` request is refused rather than given a partition
   - **Validates**: `amd.com/gpu` maps onto the whole-GPU DeviceClass before the node is
     filled, every GPU is in cpx before the request, the Pod reaches a scheduler decision
     and does not run, and nothing is allocated to it on a partitioned GPU

7. **test_dra_autopartition_one_layout_per_gpu**
   - **Purpose**: A GPU holds one compute layout at a time, while others are unaffected

8. **test_dra_autopartition_memory_mode_taints**
   - **Purpose**: A claim's memory mode taints every device on the node needing another

9. **test_dra_autopartition_layout_reuse_without_reload**
   - **Purpose**: A claim for a layout the node already holds does not reload the driver

10. **test_dra_autopartition_unsupported_layout**
    - **Purpose**: A layout the hardware cannot provide is not quietly handed over

11. **test_dra_autopartition_spx_device_class_without_extended_resource_name**
    - **Purpose**: The whole-GPU DeviceClass still exists when the extended resource name
      is cleared (`deviceClass.extendedResourceName=""`)
    - **Validates**: `gpu.amd.com-spx` exists, and neither it nor `gpu.amd.com` carries
      `extendedResourceName`
    - **Note**: Helm only; the operator's DeviceConfig does not expose this value

12. **test_dra_autopartition_device_metadata_on_partition_device**
    - **Purpose**: With AutoPartition and DeviceMetadata both on, a Pod holding a cpx
      partition device gets its metadata file
    - **Validates**: the plugin reports DeviceMetadata enabled, the claim is allocated and
      its Pod runs, the node reports the GPU in the claimed layout, and the file's
      `computePartition`, `memoryPartition`, `gpuIndex` and `pciAddr` match the slice
    - **Note**: Needs Kubernetes 1.37. The Pod reads the file with `kubectl exec`, and
      the check is shared with the operator suite's DeviceMetadata case

13. **test_dra_autopartition_multi_device_claim**
    - **Purpose**: One claim for several devices gets one from each GPU, whole or partitioned
    - **Validates**: a claim for four spx devices and one for four cpx devices are each
      given four devices of that layout on four different GPUs, the Pod runs, and the node
      reports each GPU in the layout
    - **Note**: Needs a node with four or more partition-capable GPUs, idle

- **Fixtures**: `autopartition_install`, `gpu_cluster`, `dra_driver_namespace`, `dra_api_version`
- **kubectl equivalents**:
  - `kubectl get resourceslices -o yaml`
  - `kubectl get deviceclass gpu.amd.com-spx -o yaml`
  - `helm upgrade <release> <chart> -n <namespace> --reset-values --set featureGates.AutoPartition=true`

### test_dra_autopartition_endurance.py

Runs AutoPartition for many hours instead of a quick check. Skipped unless `DRA_ENDURANCE_HOURS`
is set, and without a node that has eight or more partition-capable GPUs, so no regular run
starts it. The job picks the testbed and sets the hours; there is no job for it yet.

**Tests (1):**

1. **test_dra_autopartition_endurance**
   - **Purpose**: AutoPartition keeps working, and the node returns to its start, over many hours
   - **Validates**: epochs, each in one memory mode, with a PyTorch workload
     on one GPU, busybox Pods on two more and a claim for 2 or 4 devices; half way the busybox
     Pods are reclaimed in another compute layout and a spare GPU takes short claims in turn.
     Every third epoch stays in the previous memory mode, which covers a claim that needs no
     reload. Every Pod runs, the node reports the layouts claimed, the PyTorch iteration count
     keeps rising, amdgpu reloads only when the memory mode changed, and after release no claim
     or taint is left, the same devices are published and the ResourceClaim count is unchanged
   - **Note**: One line per epoch goes to `dra_endurance_epochs.jsonl` in the log directory, with
     Pod start times, plugin memory and restarts, ResourceSlice count and new amdgpu dmesg errors;
     the first failed check stops the run. At the end the Pod start time (with and without a
     reload) and the plugin memory must not have grown more than 100 percent from the first third of
     the run to the last, by median; restarts and dmesg errors are recorded only

- **Run**: `DRA_ENDURANCE_HOURS=36 pytest k8/gpu-operator-dra-driver/test_dra_autopartition_endurance.py`

## Fixtures

### Session-Scoped Fixtures

Located in `conftest.py`:

- **`dra_api_version`**: Detects and validates DRA API version (v1beta1 or v1)
- **`dra_driver_release_name`**: Returns DRA driver Helm release name
- **`dra_driver_namespace`**: Returns DRA driver namespace
- **`init_dra_testbed`**: Session setup (cleanup before tests, create namespace, validate DRA API)

### Module-Scoped Fixtures

Located in `conftest.py`:

- **`amdgpu_driver_install`**:
  - Installs AMDGPU driver via DeviceConfig CR
  - Depends on `gpu_operator_install` (from `k8/conftest.py`)
  - Waits for KMM module build/load to complete

- **`dra_driver_install`**:
  - Installs DRA driver Helm chart
  - Depends on `amdgpu_driver_install`
  - Waits for DRA driver pods to be ready
  - No cleanup (by design - allows manual inspection)

### Test-Specific Fixtures

Located in test files:

- **`gpu_hardware_info`** (in `test_dra_driver_attributes.py`):
  - Collects hardware info for all GPU nodes once per test module
  - Spawns debug pods to run `lspci` and read sysfs
  - Returns dict mapping `node_name -> hardware_data`
  - Reduces pod creation from 3N to N (where N = number of nodes)

## Test Execution

### Run All DRA Tests

```bash
pytest tests/pytests/k8/dra-driver
```

### Run Specific Test File

```bash
pytest tests/pytests/k8/dra-driver/test_dra_driver_install.py
pytest tests/pytests/k8/dra-driver/test_dra_driver_attributes.py
```

### Run Specific Test

```bash
pytest tests/pytests/k8/dra-driver/test_dra_driver_install.py::test_dra_driver_install
pytest tests/pytests/k8/dra-driver/test_dra_driver_attributes.py::test_dra_driver_device_attributes
```

### Run with Verbose Output

```bash
pytest tests/pytests/k8/dra-driver -v --log-cli-level=INFO
```

## Fixture Dependency Chain

```text
Session Setup:
  init_dra_testbed
    ↓
  dra_api_version (validates K8s version and DRA API)

Module-Level (per test file):
  gpu_operator_install (from k8/conftest.py)
    ↓
  amdgpu_driver_install (creates DeviceConfig CR)
    ↓
  dra_driver_install (installs DRA driver Helm chart)
    ↓
  Tests execute
    ↓
  Cleanup (DeviceConfig deleted, GPU operator uninstalled)
```

## Test Design Principles

1. **Module-scoped fixtures**: Each test file gets fresh GPU operator + driver install
2. **No auto-cleanup**: Fixtures don't cleanup to allow manual inspection after test failure
3. **Test isolation**: `test_dra_driver_uninstall` reinstalls after testing uninstall
4. **Order independence**: Tests can run in any order (via reinstall in uninstall test)
5. **Hardware correlation**: Attributes validated against actual hardware, not just existence checks

## Debugging

### View DRA Driver Logs

```bash
kubectl logs -n kube-amd-gpu-dra -l app.kubernetes.io/name=k8s-gpu-dra-driver
```

### Check ResourceSlices

```bash
kubectl get resourceslices.resource.k8s.io
kubectl get resourceslices -o yaml
```

### Check DeviceClass

```bash
kubectl get deviceclasses.resource.k8s.io
kubectl describe deviceclass gpu.amd.com
```

### Verify DRA API Version

```bash
# For K8s 1.32-1.33 (v1beta1)
kubectl api-resources | grep resource.k8s.io/v1beta1

# For K8s 1.34+ (v1)
kubectl api-resources | grep resource.k8s.io/v1
```

### Manual Cleanup

If tests fail and leave resources:

```bash
# Uninstall DRA driver
helm uninstall amd-gpu-dra-driver -n kube-amd-gpu-dra

# Delete DeviceConfig
kubectl delete deviceconfig -n kube-amd-gpu --all

# Uninstall GPU operator
helm uninstall gpu-operator -n kube-amd-gpu
```

## Known Issues / Limitations

1. **Test ordering**: While tests maintain isolation via reinstall, pytest default ordering works. For guaranteed order, `pytest_collection_modifyitems` could be added.

2. **Cleanup philosophy**: Fixtures intentionally don't cleanup automatically. This allows manual inspection but means failed tests leave resources.

3. **Hardware info collection**: Uses privileged debug pods to collect hardware info. Requires cluster permissions to create pods.

4. **K8s version dependency**: Tests require K8s 1.32+ with DRA API enabled. Automatically skipped on older versions.

## Contributing

When adding new DRA driver tests:

1. Follow the existing fixture pattern
2. Use `K8Helper.triage()` for validation assertions
3. Add detailed docstrings explaining what's being validated
4. Include kubectl equivalent commands in comments
5. Update this README with new test descriptions
6. Ensure tests maintain independence (can run in any order)

## References

- [DRA Driver Attributes Documentation](https://github.com/ROCm/k8s-gpu-dra-driver/blob/main/docs/driver-attributes.md)
- [Kubernetes DRA Documentation](https://kubernetes.io/docs/concepts/scheduling-eviction/dynamic-resource-allocation/)
- [DRA API Reference](https://kubernetes.io/docs/reference/generated/kubernetes-api/v1.31/#resourceslice-v1beta1-resource-k8s-io)
