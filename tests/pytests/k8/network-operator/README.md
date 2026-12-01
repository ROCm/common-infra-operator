# Overview
This repository contains a pytest-based integration test suite that validates the behavior of a Kubernetes NetworkConfig custom resource and a metrics exporter that exposes Prometheus‑formatted metrics on nodePorts.

## Test Files
- **test_update_operands.py** - Updates operand images, upgrades network operator on master node via helm, and updates CNI image using latest main-* tag discovered on master
- **test_update_throttle_operand.py** - Updates operand images to latest v1.2.0-* / nic-v1.2.0-* throttle branch builds; skips if already current
- **test_network_operator_metrics_exporter.py** - Core metrics exporter functionality tests
- **test_network_operator_rbac_metrics_exporter.py** - RBAC-enabled metrics exporter tests using mTLS
- **test_network_operator_nicctl.py** - Tests for nicctl commands on operator pods
- **test_network_operator_node_labeller.py** - Tests for enabling/disabling node labeller and validating node labels
- **util.py** - Shared utility functions for Kubernetes operations
- **set_env.py** - Environment setup script for copying kubeconfig
- **env.json** - Environment configuration file with cluster details

## Recommended Test Execution Order

Run tests in the following order so operand image updates are applied before validation suites:

1. **test_update_operands.py** — upgrade to latest `main-*` builds
2. **test_update_throttle_operand.py** — upgrade to latest `v1.2.0-*` throttle builds
3. **test_network_operator_metrics_exporter.py**
4. **test_network_operator_node_labeller.py**
5. **test_network_operator_nicctl.py**
6. **test_network_operator_rbac_metrics_exporter.py**

Example:

```bash
pytest -v \
  test_update_operands.py \
  test_update_throttle_operand.py \
  test_network_operator_metrics_exporter.py \
  test_network_operator_node_labeller.py \
  test_network_operator_nicctl.py \
  test_network_operator_rbac_metrics_exporter.py
```


## Prerequisites 
1. pytest
2. kubernetes Python client
3. Access to a Kubernetes cluster with:
4. The NetworkConfig CRD (kind: NetworkConfig) installed in namespace kube-amd-network
5. Workload pods in the default namespace with names that allow selection for vf-workload vs others
6. The nodes and pods configured so test traffic and curl succeed (e.g., container shell present, curl installed, IB tools if IB traffic is used)
7. IMPORTANT HARD REQUIREMENT: If a workload is running on a VM node, the corresponding workload pod name and the matching NetworkConfig name MUST start with the prefix vf-. VM-hosted workloads require vf-‑prefixed NetworkConfig objects and vf-‑prefixed workload pod names so the tests can match workloads to configs correctly.
8. KUBECONFIG environment variable set (or default kubeconfig available)

## Environment Variables

### util.py
- **KUBECONFIG** — Path to kubeconfig file for cluster authentication (optional, uses default if not set)
- **TEST_MAX_WORKERS** — Maximum concurrency for ThreadPoolExecutor (default: 6)
- **LOCAL_CERT_DIR** — Directory containing mTLS certificates (client.crt, client.key, ca.crt) for RBAC metrics tests (default: ~/certs)

### test_network_operator_rbac_metrics_exporter.py
- **NETWORKCONFIG_NAME** — Name of the NetworkConfig resource to use for RBAC tests (default: "test-networkconfig")

### test_update_operands.py
- **CNI_REGISTRY_CREDS** — Optional docker registry credentials in `user:token` format for CNI tag lookup (if unset, credentials are read from the `amdpsdo-secret` dockerconfigjson secret in `kube-amd-network`)

### test_update_throttle_operand.py
- **CNI_REGISTRY_CREDS** — Same as above; used for skopeo-based CNI tag lookup on the master node (falls back to `amdpsdo-secret` secret)

### Environment Configuration File
Create an env.json file in this directory with your environment details. The setup script selects the master node from RawJSON.instances where type is master.

```json
{
  "ID": "target-29832777",
  "Instances": [
    {
      "ID": 0,
      "Name": "AINIC-SC-TESTBED-1",
      "Type": "generic",
      "RawJSON": {
        "deployment": "k8",
        "instances": [
          {
            "ip": "<master-node-ip>",
            "password": "<password>",
            "type": "master",
            "username": "<username>"
          },
          {
            "ip": "<worker-node-ip>",
            "password": "<password>",
            "type": "worker",
            "username": "<username>"
          }
        ],
        "name": "my-netop-testbed"
      }
    }
  ]
}
 ```

Master selection rules used by set_env.py:
- Search order: Instances array, then RawJSON.instances array
- Master match rule: first entry whose type equals master (case-insensitive)
- Required fields on the selected master entry: ip, username, password

Additional requirements for master-node flows used by `test_update_operands.py` and `test_update_throttle_operand.py`:
- Local pytest host: `sshpass` and `ssh` must be available
- Master node: `helm` available for operator upgrade test
- Master node: `docker` and `sudo` available for CNI tag discovery via skopeo image



## High-level test list (pytest functions)

### test_update_operands.py

1. **test_update_device_plugin_image** — updates `spec.devicePlugin.devicePluginImage` to latest `main-*`, then validates DaemonSet rollout and pod image
2. **test_update_node_labeller_image** — updates `spec.devicePlugin.nodeLabellerImage` to latest `main-*`, then validates DaemonSet rollout and pod image
3. **test_update_metrics_exporter_image** — updates `spec.metricsExporter.image` to latest `exporter-0.0.1-*`, then validates DaemonSet rollout and pod image
4. **test_update_all_operand_images** — updates all three operand images in one pass per NetworkConfig and validates rollouts
5. **test_update_operator** — gets current APP VERSION from helm on master, upgrades to latest build from assets server tarball, then confirms APP VERSION
6. **test_update_cni_plugin_image** — gets latest CNI `main-*` tag on master using skopeo via docker, updates NetworkConfig via Kubernetes API, and validates rollout only for configs where CNI is enabled

Notes for CNI update path handling:
- Preferred field path: `spec.secondaryNetwork.cniPlugins`
- Legacy fallback path: `spec.cniPlugins`

### test_update_throttle_operand.py

Updates operands to the latest `v1.2.0-*` (throttle branch) builds. Each test skips if the image is already at the latest tag. Execution order: operator first, then individual operands.

Tag patterns:
- Device plugin, node labeller, CNI plugins, operator: `v1.2.0-<N>`
- Metrics exporter: `nic-v1.2.0-<N>`

Docker repos (all under `docker.io/amdpsdo/`):
- `k8s-network-device-plugin`
- `k8s-network-node-labeller`
- `device-metrics-exporter-ainic`
- `k8s-cni-plugins`

1. **test_update_throttle_operator** — gets current APP VERSION from helm on master, discovers latest `v1.2.0-*` build from assets server, upgrades via helm tarball, then confirms APP VERSION changed. Skips if already at latest.
2. **test_update_throttle_device_plugin_image** — updates `spec.devicePlugin.devicePluginImage` to latest `v1.2.0-*` tag from assets server, validates DaemonSet rollout and pod image. Skips if already current.
3. **test_update_throttle_node_labeller_image** — updates `spec.devicePlugin.nodeLabellerImage` to latest `v1.2.0-*` tag from assets server, validates DaemonSet rollout and pod image. Skips if already current.
4. **test_update_throttle_metrics_exporter_image** — updates `spec.metricsExporter.image` to latest `nic-v1.2.0-*` tag from assets server, validates DaemonSet rollout and pod image. Skips if already current.
5. **test_update_throttle_cni_plugin_image** — discovers latest `v1.2.0-*` CNI tag using skopeo on master node via SSH, updates `spec.cniPlugins.image` (or `spec.secondaryNetwork.cniPlugins.image`), validates rollout only for configs where CNI is enabled. Skips if already current.

**Note on node readiness:** An autouse pytest fixture in conftest.py automatically skips tests when their target workload nodes are not Ready. Tests ending in `_pf` are skipped if PF nodes are not Ready, tests ending in `_vf` are skipped if VF nodes are not Ready, and all `test_update_operands.py` tests are skipped if any workload node is not Ready. Node readiness is checked once and cached for the session.

### test_network_operator_metrics_exporter.py

**Note:** Tests are separated into PF (Physical Function) and VF (Virtual Function) versions to isolate testing of bare-metal vs VM-hosted workloads. PF tests operate on non-VF configs and pods (no vf- prefix), while VF tests operate on VF configs and pods (vf- prefix required). All helper functions live in util.py; the test file contains only test cases and constants.

**Note on QP metrics:** QP (Queue Pair) metrics are only exposed via `/metrics?debug=qp`, not the standard `/metrics` endpoint. PF field validation tests fetch both endpoints and merge results.

**Note on PRI field naming:** The metrics endpoint exports PRI fields with an underscore before the digit (e.g. `ETH_FRAMES_RX_PRI0` in the configmap becomes `eth_frames_rx_pri_0` in metrics). Tests normalize this automatically.

**Note on IB traffic:** IB traffic is run once upfront by `test_ib_traffic_across_workloads` (test #2) using per-interface RDMA device discovery. Individual tests no longer run `run_ib_traffic` themselves, except for `test_metrics_change_after_traffic_pf`, `test_metrics_change_after_traffic_vf`, and `test_debug_qp_endpoint_has_no_qp_stats_vf` which need before/after traffic snapshots.

1. **test_all_pods_running** — enumerate pods and log non-running pods

2. **test_ib_traffic_across_workloads** — discover RDMA interfaces from pod network-status annotations; run ib_write_bw server/client across two workload pods on each interface pair (any workload, not PF/VF specific)

3. **test_ib_traffic_and_pull_metrics_pf** — run IB traffic in PF workload pods and validate metrics from nodePorts (non-VF configs only)

4. **test_ib_traffic_and_pull_metrics_vf** — run IB traffic in VF workload pods and validate metrics from nodePorts (VF configs only)

5. **test_update_nodeport_and_verify_metrics_pull_pf** — patch PF nodePorts to 32521, validate metrics, revert (non-VF configs only)

6. **test_update_nodeport_and_verify_metrics_pull_vf** — patch VF nodePorts to 32520, validate metrics, revert (VF configs only)

7. **test_disable_metrics_exporter_and_verify_no_metrics_pf** — disable PF exporters and assert no numeric metrics returned (non-VF configs only)

8. **test_disable_metrics_exporter_and_verify_no_metrics_vf** — disable VF exporters and assert no numeric metrics returned (VF configs only)

9. **test_out_of_range_nodeport_pf** — ensure out-of-range nodePort is rejected for PF configs (non-VF configs only)

10. **test_out_of_range_nodeport_vf** — ensure out-of-range nodePort is rejected for VF configs (VF configs only)

11. **test_pull_metrics_using_source_port_pf** — test that both nodePort and source port endpoints return valid metrics for PF workloads (non-VF configs only)

12. **test_pull_metrics_using_source_port_vf** — test that both nodePort and source port endpoints return valid metrics for VF workloads (VF configs only)

13. **test_default_source_port_cluster_ip_pf** — test ClusterIP serviceType with default source port for PF workloads (verifies old nodePort fails and source port works, non-VF configs only)

14. **test_default_source_port_cluster_ip_vf** — test ClusterIP serviceType with default source port for VF workloads (verifies old nodePort fails and source port works, VF configs only)

15. **test_custom_source_port_cluster_ip_pf** — test ClusterIP serviceType with custom source port 2001 for PF workloads (verifies old nodePort fails and custom port works, non-VF configs only)

16. **test_custom_source_port_cluster_ip_vf** — test ClusterIP serviceType with custom source port 2001 for VF workloads (verifies old nodePort fails and custom port works, VF configs only)

17. **test_config_map_fields_in_metrics_pf** — validate all metric fields from configmap.yaml are present in PF workload metrics; also fetches `/metrics?debug=qp` for QP fields (non-VF configs only)

18. **test_config_map_fields_in_metrics_vf** — validate RDMA_ and ETH_ metric fields from configmap.yaml are present in VF workload metrics (VF configs only)

19. **test_host_network_false_metrics_access_pf** — set metricsExporter.hostNetwork=false for PF configs and verify podIP endpoint passes while nodeIP endpoint fails (non-VF configs only)

20. **test_host_network_false_metrics_access_vf** — set metricsExporter.hostNetwork=false for VF configs and verify podIP endpoint passes while nodeIP endpoint fails (VF configs only)

21. **test_custom_configmap_metrics_port_pf** — apply a custom configmap via the master node and verify metrics are served on the configured port for PF (non-VF configs only)

22. **test_custom_configmap_metrics_port_vf** — apply a custom configmap via the master node and verify metrics are served on the configured port for VF (VF configs only)

23. **test_custom_configmap_metrics_prefix_pf** — verify the default amd_ NIC metric prefix is exposed for PF configs (non-VF configs only)

24. **test_custom_configmap_metrics_prefix_vf** — verify the default amd_ NIC metric prefix is exposed for VF configs (VF configs only)

25. **test_custom_configmap_metrics_labels_pf** — verify NIC labels and CLUSTER_NAME custom label are exposed on NIC metrics for PF configs (non-VF configs only)

26. **test_custom_configmap_metrics_labels_vf** — verify NIC labels and CLUSTER_NAME custom label are exposed on NIC metrics for VF configs (VF configs only)

27. **test_remove_eth_fields_pf** — remove all ETH_ fields from NICConfig and verify ETH metrics are not exported for PF (non-VF configs only)

28. **test_remove_eth_fields_vf** — remove all ETH_ fields from NICConfig and verify ETH metrics are not exported for VF (VF configs only)

29. **test_replace_first_three_fields_pf** — replace NICConfig.Fields with first three fields and verify only those are exported for PF (non-VF configs only)

30. **test_replace_first_three_fields_vf** — replace NICConfig.Fields with first three fields and verify only those are exported for VF (VF configs only)

31. **test_empty_fields_array_pf** — set NICConfig.Fields to empty array and verify no NIC metrics are exported for PF (non-VF configs only)

32. **test_empty_fields_array_vf** — set NICConfig.Fields to empty array and verify no NIC metrics are exported for VF (VF configs only)

33. **test_remove_labels_label_distribution_pf** — remove labels from NICConfig and verify label distribution changes for PF (non-VF configs only)

34. **test_remove_labels_label_distribution_vf** — remove labels from NICConfig and verify label distribution changes for VF (VF configs only)

35. **test_lif_qp_sum_matches_debug_qp_pf** — verify each `lif_qp_*_total` metric from `/metrics` equals the sum of per-QP values from `/metrics?debug=qp` (PF only, read-only test). Dynamically discovers all `lif_qp_*_total` metrics — covers QP_SQ_REQ_TX_*, QP_SQ_REQ_RX_*, QP_SQ_QCN_*, QP_RQ_RSP_TX_*, QP_RQ_RSP_RX_*, QP_RQ_QCN_* families

36. **test_metrics_change_after_traffic_pf** — fetch PF metrics before and after IB traffic; fail if no metric values changed (non-VF configs only)

37. **test_metrics_change_after_traffic_vf** — fetch VF metrics before and after IB traffic; fail if no metric values changed (VF configs only)

38. **test_debug_qp_endpoint_has_no_qp_stats_vf** — verify `/metrics?debug=qp` does NOT return per-QP metrics for VF workloads (VF configs only)

39. **test_metrics_with_zero_replicas_pf** — scale PF workload deployment to 0 replicas, verify all configmap fields are still present in `/metrics` and `/metrics?debug=qp`, then scale back to 1 and confirm workloads are healthy (non-VF configs only)

40. **test_metrics_with_zero_replicas_vf** — scale VF workload deployment to 0 replicas, verify all RDMA_/ETH_ configmap fields are still present in `/metrics`, then scale back to 1 and confirm workloads are healthy (VF configs only)

### test_network_operator_rbac_metrics_exporter.py

**Note:** RBAC tests are separated into PF (Physical Function) and VF (Virtual Function) versions to isolate testing of bare-metal vs VM-hosted workloads with mTLS authentication. PF tests operate on non-VF configs and pods (no vf- prefix), while VF tests operate on VF configs and pods (vf- prefix required).

1. **test_rbac_disabled_metrics_fail_pf** — verify metrics fetch fails when RBAC is disabled for PF configs (non-VF configs only)
2. **test_rbac_disabled_metrics_fail_vf** — verify metrics fetch fails when RBAC is disabled for VF configs (VF configs only)
3. **test_rbac_node_port_pf** — test RBAC-enabled metrics exporter with mTLS using curl_metrics_from_local for PF workloads (non-VF configs only)
4. **test_rbac_node_port_vf** — test RBAC-enabled metrics exporter with mTLS using curl_metrics_from_local for VF workloads (VF configs only)
5. **test_rbac_node_port_custom_port_pf** — test RBAC with custom nodePort 32521 for PF configs (non-VF configs only)
6. **test_rbac_node_port_custom_port_vf** — test RBAC with custom nodePort 32520 for VF configs (VF configs only)
7. **test_rbac_source_port_pf** — test RBAC using source port from NetworkConfig spec for PF workloads (non-VF configs only)
8. **test_rbac_source_port_vf** — test RBAC using source port from NetworkConfig spec for VF workloads (VF configs only)
9. **test_rbac_source_port_custom_pf** — test RBAC with custom source port 2001 for PF workloads (non-VF configs only)
10. **test_rbac_source_port_custom_vf** — test RBAC with custom source port 2001 for VF workloads (VF configs only)
11. **test_rbac_disable_https_true_metrics_fail_pf** — verify metrics fetch fails when RBAC is enabled with disableHttps=True for PF configs (non-VF configs only)
12. **test_rbac_disable_https_false_metrics_succeed_pf** — verify metrics fetch succeeds when RBAC is enabled with disableHttps=False for PF configs (non-VF configs only)
13. **test_rbac_disable_https_true_metrics_fail_vf** — verify metrics fetch fails when RBAC is enabled with disableHttps=True for VF configs (VF configs only)
14. **test_rbac_disable_https_false_metrics_succeed_vf** — verify metrics fetch succeeds when RBAC is enabled with disableHttps=False for VF configs (VF configs only)

### test_network_operator_node_labeller.py

**Note:** Node labeller tests are separated into PF (Physical Function) and VF (Virtual Function) versions. PF tests operate on non-VF NetworkConfigs (no vf- prefix), while VF tests operate on VF NetworkConfigs (vf- prefix required). Tests verify that node labels (amd.com/nic.driver-name, amd.com/nic.driver-version, amd.com/nic.product-name) are properly added or removed based on the enableNodeLabeller setting.

1. **test_disable_node_labeller_removes_labels_pf** — disable node labeller for PF configs and verify node labels are removed (non-VF configs only)
2. **test_enable_node_labeller_adds_labels_pf** — enable node labeller for PF configs and verify node labels are present (non-VF configs only)
3. **test_disable_node_labeller_removes_labels_vf** — disable node labeller for VF configs and verify node labels are removed (VF configs only)
4. **test_enable_node_labeller_adds_labels_vf** — enable node labeller for VF configs and verify node labels are present (VF configs only)

### test_network_operator_nicctl.py

**Note:** Tests validate nicctl commands on operator pods (device-plugin, metrics-exporter, node-labeler). Tests are parametrized across all three pod types and separated into PF and VF versions.

#### PF Tests (Physical Function nodes):
1. **test_nicctl_show_card_json_pf** — Test `nicctl show card --json` on PF nodes, validate JSON output with nic array containing id and BDF fields
2. **test_nicctl_show_port_json_pf** — Test `nicctl show port --json` on PF nodes
3. **test_nicctl_show_version_host_software_json_pf** — Test `nicctl show version host-software --json` on PF nodes
4. **test_nicctl_show_port_statistics_json_pf** — Test `nicctl show port statistics -j` on PF nodes
5. **test_nicctl_show_lif_statistics_json_pf** — Test `nicctl show lif statistics -j` on PF nodes
6. **test_nicctl_show_port_with_card_id_pf** — Test `nicctl show port --card <nicID> -j` on PF nodes (extracts NIC ID from card output first)
7. **test_nicctl_show_lif_with_card_id_pf** — Test `nicctl show lif --card <nicID> -j` on PF nodes (extracts NIC ID from card output first)
8. **test_nicctl_show_rdma_queue_pair_statistics_pf** — Test `nicctl show rdma queue-pair statistics --card <nicID> -j` on PF nodes
9. **test_nicctl_show_lif_with_lif_id_pf** — Test `nicctl show lif -l <lifID> -j` on PF nodes (extracts LIF ID from lif output first)

#### VF Tests (Virtual Function nodes):
1. **test_nicctl_show_card_json_vf** — Test `nicctl show card --json` on VF nodes (expects error: "No AMD NICs detected")
2. **test_nicctl_show_port_json_vf** — Test `nicctl show port --json` on VF nodes (expects error)
3. **test_nicctl_show_version_host_software_json_vf** — Test `nicctl show version host-software --json` on VF nodes (may work or error)
4. **test_nicctl_show_port_statistics_json_vf** — Test `nicctl show port statistics -j` on VF nodes (expects error)
5. **test_nicctl_show_lif_statistics_json_vf** — Test `nicctl show lif statistics -j` on VF nodes (expects error)

#### Other Tests:
1. **test_nicctl_commands_on_operator_pods** — Verify all operator pod types are running (device-plugin, metrics-exporter, node-labeler)

## Key helper functions (util.py)

### Kubernetes Configuration
- **load_kube_config()** — Load kubeconfig for cluster authentication

### NetworkConfig CRD Operations
- **discover_networkconfig_crd()** — Discover NetworkConfig CRD details (group, version, plural)
- **list_networkconfigs_custom(namespace)** — List all NetworkConfig custom resources in namespace
- **get_networkconfig_custom(namespace, name)** — Get specific NetworkConfig CR by name
- **replace_networkconfig_custom(namespace, name, body)** — Replace NetworkConfig CR with new body
- **patch_networkconfig_custom(namespace, name, patch_body)** — Patch NetworkConfig CR with partial updates
- **replace_with_retry(namespace, name, body, max_attempts=5, backoff=0.5)** — Replace resource with retries on 409 conflicts

### Pod and Node Operations
- **list_pods(v1, namespace=None)** — List all pods in namespace
- **list_workloads(v1, namespace="default")** — List workload pods (Running, Pending, or Unknown)
- **get_node_ip(v1, node_name, max_retries=3, retry_delay=1.0)** — Get node InternalIP with retry logic
- **is_node_ready(v1, node_name)** — Check if a Kubernetes node has condition Ready=True
- **exec_in_pod_sync(v1, pod_name, namespace, cmd, timeout=120)** — Execute command synchronously in pod
- **get_operator_pods(v1, namespace="kube-amd-network")** — Get operator pods grouped by type (device-plugin, metrics-exporter, node-labeler), separated into PF and VF pods
- **get_pf_vf_workload_pods(v1, namespace="default")** — Get PF and VF workload pods as separate lists

### Nicctl Command Operations
- **exec_nicctl_command(v1, pod_name, namespace, cmd)** — Execute nicctl command in pod and return (output, error). Automatically removes "Defaulted container" warnings from output
- **is_valid_json(text)** — Check if text is valid JSON or Python dict format (accepts both double and single quotes)
- **extract_nic_ids(output)** — Extract NIC IDs from nicctl show card output (supports JSON, Python dict, and text table formats)
- **extract_lif_ids(output)** — Extract LIF IDs from nicctl show lif output (supports JSON, Python dict with nested structure, and text table formats)

### InfiniBand and Metrics
- **get_rdma_interfaces(pod)** — Parse pod `k8s.v1.cni.cncf.io/network-status` annotation and return list of RDMA interfaces with ip, rdma_device, and interface name (defined in test_network_operator_metrics_exporter.py)
- **run_ib_server(v1, pod_name, ns, rdma_device, timeout)** — Start `ib_write_bw` server on a specific RDMA device inside a pod (defined in test_network_operator_metrics_exporter.py)
- **run_ib_client(v1, pod_name, ns, rdma_device, server_ip, timeout)** — Run `ib_write_bw` client targeting a server IP on a specific RDMA device (defined in test_network_operator_metrics_exporter.py)
- **cleanup_ib_processes(v1, pod_name, ns)** — Kill lingering ib_write_bw processes in a pod (defined in test_network_operator_metrics_exporter.py)
- **run_ib_traffic(v1, pod_name, ns)** — Run InfiniBand traffic test inside pod using COMPOSITE_IB_CMD
- **pull_metrics(v1, pod_name, ns, port, node_ip)** — Curl metrics from http://nodeIP:port/metrics from a pod
- **node_metrics_have_numeric(v1, pod_name, ns, node_ip, port)** — Check if metrics endpoint returns numeric Prometheus lines
- **wait_for_metrics_ready(v1, pod_name, ns, node_ip, port, timeout=30, interval=1.0)** — Wait for metrics to be available with polling
- **get_metrics_nodeport_from_networkconfig(v1_custom, namespace, name)** — Extract metrics nodePort from NetworkConfig spec

### mTLS and Local Metrics
- **curl_metrics_from_local(node_ip, port, service_name, client_crt, client_key, ca_crt, extra_headers, source_port, timeout)** — Fetch metrics from local machine using mTLS certificates (client.crt, client.key, ca.crt). Optional source_port parameter adds --local-port flag to curl command
- **_run_local(cmd, timeout=10)** — Run shell command locally and return (returncode, stdout, stderr)

### Prometheus Integration
- **detect_prometheus_base_url_from_k8s(namespace="monitoring")** — Auto-detect Prometheus service URL from Kubernetes cluster

### Master-Node Operations
- **master_node_from_env_config(base_dir)** — Read environment config (warmd.json or env.json) and return master node connection details
- **run_on_master(master, command, timeout=120)** — Run shell command on master node via SSH
- **copy_file_to_master(master, local_path, remote_path, timeout=120)** — Copy local file to master via scp
- **delete_file_on_master(master, remote_path)** — Delete a file on the master node via SSH
- **delete_file_on_master_quietly(master, configmap_name)** — Delete rendered configmap YAML from master's home directory (suppresses errors)
- **delete_configmap_quietly(v1, namespace, configmap_name)** — Delete a K8s ConfigMap, suppressing 404 errors
- **patch_networkconfig_on_master(master, namespace, name, configmap_name)** — Patch NetworkConfig's metricsExporter.config.name via kubectl on master
- **apply_configmap_on_master(master, configmap_name, namespace, template_path)** — Render configmap template, copy to master, apply with kubectl
- **apply_configmap_doc_on_master(master, config_doc, configmap_name, namespace)** — Copy prepared ConfigMap doc to master and apply with kubectl

### ConfigMap Operations
- **load_configmap_template(path)** — Load configmap YAML template from file
- **build_configmap_for_target(template_doc, target_name, namespace)** — Deep-copy template and set name/namespace
- **update_configmap_config_json(config_map_doc, ...)** — Update config.json fields (server_port, metrics_prefix, nic_custom_labels, nic_fields, nic_labels)
- **configmap_metrics_port(config_map_doc)** — Extract metrics server port from ConfigMap data.config.json
- **load_nic_fields_from_configmap(template_path)** — Load NICConfig.Fields from configmap.yaml
- **load_nic_labels_from_configmap(path)** — Load NICConfig.Labels from configmap.yaml
- **load_nic_custom_labels_from_configmap(path)** — Load NICConfig.CustomLabels from configmap.yaml

### Test Helper Orchestrators (util.py)
- **verify_custom_configmap_prefix_and_labels(target_vf, configmap_name, metrics_prefix, cluster_name, template_path, verify_prefix, verify_labels)** — Apply custom configmap and verify NIC metric prefix and/or labels are exposed
- **verify_host_network_false_metrics_access(target_vf)** — Validate hostNetwork=false behavior (podIP passes, nodeIP fails)
- **verify_custom_configmap_metrics_port(target_vf, configmap_name, template_path)** — Apply custom configmap and verify metrics use configured port
- **verify_fields_removed(target_vf, configmap_name, removed_field_prefixes, template_path)** — Apply configmap and verify specific fields are removed from metrics

### Constants
- **PROM_LINE_RE** — Regex pattern to validate Prometheus metric lines
- **TEST_TIMEOUT** — 180 seconds per test timeout
- **COMPOSITE_IB_CMD** — Shell command for running IB traffic tests
- **MAX_WORKERS** — Thread pool size (default 6, configurable via TEST_MAX_WORKERS env var)
- **LOCAL_CERT_DIR** — Directory for mTLS certificates (default: ~/certs, configurable via LOCAL_CERT_DIR env var)



## Test cases (inputs / expected outputs)

### test_network_operator_metrics_exporter.py

**Test Separation:** Most tests are now separated into PF (Physical Function) and VF (Virtual Function) versions. PF tests filter for non-VF NetworkConfigs and pods (no vf- prefix), while VF tests filter for VF NetworkConfigs and pods (vf- prefix required). Each version skips if no matching configs/pods are found.

1. **test_all_pods_running**
Input: Kubernetes cluster with multiple pods
Action: enumerate pods; log non-running pods
Expected outcome: test runs and completes (it logs non-running pods but does not fail)

2. **test_ib_traffic_across_workloads** (any workload)
Input: At least 2 running workload pods in default namespace (PF or VF, any mix)
Action: parse `k8s.v1.cni.cncf.io/network-status` annotation on each pod to discover RDMA interfaces (entries with `device-info.pci.rdma-device`); extract IP and RDMA device name (e.g. `ionic_0`) per interface; for each interface pair (matched by position across the two pods), start `ib_write_bw` server on pod A then client on pod B targeting pod A's IP; clean up ib_write_bw processes after each pair
IB commands used:
  - Server: `ib_write_bw -d <rdma_device> -i 1 -n 10 -F -x 1 -D 1 -t 4 -r 4 -q 10 -b`
  - Client: `ib_write_bw -d <rdma_device> -i 1 -n 10 -F -x 1 -D 1 -t 4 -r 4 -q 10 -b <server_ip>`
Expected outcome: IB traffic completes on all interface pairs without errors; skip if fewer than 2 workload pods; fail if any interface has RDMA annotation but traffic fails

3. **test_ib_traffic_and_pull_metrics_pf** (PF version)
Input: Non-VF NetworkConfig CRs in kube-amd-network with spec.metricsExporter.nodePort; at least one Running PF workload pod in default
Action: filter non-VF configs (skip vf- prefix); filter PF pods (non-vf-workload); curl http://nodeIP:nodePort/metrics; validate numeric Prometheus lines
Expected outcome: metrics validated for each PF pod; skip if no PF configs/pods found

4. **test_ib_traffic_and_pull_metrics_vf** (VF version)
Input: VF NetworkConfig CRs (vf- prefix) in kube-amd-network with spec.metricsExporter.nodePort; at least one Running VF workload pod in default
Action: filter VF configs (require vf- prefix); filter VF pods (vf-workload prefix); curl metrics; validate numeric Prometheus lines
Expected outcome: metrics validated for each VF pod; skip if no VF configs/pods found

5. **test_update_nodeport_and_verify_metrics_pull_pf** (PF version)
Input: Non-VF NetworkConfig CRs; Running PF workload pods
Action: filter non-VF configs; store originals; patch nodePorts to 32521; validate metrics from PF pods; revert originals
Expected outcome: metrics reachable at updated port 32521; originals restored; skip if no PF configs/pods

6. **test_update_nodeport_and_verify_metrics_pull_vf** (VF version)
Input: VF NetworkConfig CRs (vf- prefix); Running VF workload pods
Action: filter VF configs; store originals; patch nodePorts to 32520; validate metrics from VF pods; revert originals
Expected outcome: metrics reachable at updated port 32520; originals restored; skip if no VF configs/pods

7. **test_disable_metrics_exporter_and_verify_no_metrics_pf** (PF version)
Input: Non-VF NetworkConfig objects with nodePort set; Running PF workload pods
Action: filter non-VF configs; patch spec.metricsExporter.enable=false; verify no numeric metrics; restore originals
Expected outcome: no numeric metrics returned from PF pods; skip if no PF configs/pods

8. **test_disable_metrics_exporter_and_verify_no_metrics_vf** (VF version)
Input: VF NetworkConfig objects with nodePort set; Running VF workload pods
Action: filter VF configs; patch spec.metricsExporter.enable=false; verify no numeric metrics; restore originals
Expected outcome: no numeric metrics returned from VF pods; skip if no VF configs/pods

9. **test_out_of_range_nodeport_pf** (PF version)
Input: Non-VF NetworkConfig CRs
Action: filter non-VF configs; attempt to set nodePort=32800 (outside range); expect API rejection
Expected outcome: all patches rejected for PF configs; skip if no PF configs

10. **test_out_of_range_nodeport_vf** (VF version)
Input: VF NetworkConfig CRs
Action: filter VF configs; attempt to set nodePort=32800 (outside range); expect API rejection
Expected outcome: all patches rejected for VF configs; skip if no VF configs

11. **test_pull_metrics_using_source_port_pf** (PF version)
Input: Non-VF NetworkConfig objects with spec.metricsExporter.nodePort and port (source port)
Action: filter non-VF configs and PF pods; curl from both nodePort and source port endpoints; validate numeric Prometheus lines
Expected outcome: both endpoints return valid metrics for PF workloads; skip if no PF configs/pods

12. **test_pull_metrics_using_source_port_vf** (VF version)
Input: VF NetworkConfig objects with spec.metricsExporter.nodePort and port (source port)
Action: filter VF configs and VF pods; curl from both nodePort and source port endpoints; validate numeric Prometheus lines
Expected outcome: both endpoints return valid metrics for VF workloads; skip if no VF configs/pods

13. **test_default_source_port_cluster_ip_pf** (PF version)
Input: Non-VF NetworkConfig objects with spec.metricsExporter.port and existing nodePort
Action: filter non-VF configs; save originals; patch serviceType="ClusterIP"; wait 10s; test PF pods; old nodePort should fail, source port should work; restore originals
Expected outcome: old nodePort blocked, source port accessible for PF workloads; skip if no PF configs/pods

14. **test_default_source_port_cluster_ip_vf** (VF version)
Input: VF NetworkConfig objects with spec.metricsExporter.port and existing nodePort
Action: filter VF configs; save originals; patch serviceType="ClusterIP"; wait 10s; test VF pods; old nodePort should fail, source port should work; restore originals
Expected outcome: old nodePort blocked, source port accessible for VF workloads; skip if no VF configs/pods

15. **test_custom_source_port_cluster_ip_pf** (PF version)
Input: Non-VF NetworkConfig objects with existing nodePort
Action: filter non-VF configs; save originals; patch serviceType="ClusterIP" and port=2001; wait 10s; test PF pods; old nodePort should fail, port 2001 should work; restore originals
Expected outcome: old nodePort blocked, custom port 2001 accessible for PF workloads; skip if no PF configs/pods

16. **test_custom_source_port_cluster_ip_vf** (VF version)
Input: VF NetworkConfig objects with existing nodePort
Action: filter VF configs; save originals; patch serviceType="ClusterIP" and port=2001; wait 10s; test VF pods; old nodePort should fail, port 2001 should work; restore originals
Expected outcome: old nodePort blocked, custom port 2001 accessible for VF workloads; skip if no VF configs/pods

17. **test_config_map_fields_in_metrics_pf** (PF version)
Input: Non-VF NetworkConfig objects; configmap.yaml containing list of expected NIC metric field names
Action: filter non-VF configs and PF pods; load expected fields from configmap.yaml data.config.json NICConfig.Fields; fetch /metrics and /metrics?debug=qp; merge metric names; normalize PRI field names; validate all fields present
Expected outcome: all metric fields from configmap.yaml NICConfig.Fields present in PF metrics (including QP fields via debug endpoint); skip if no PF configs/pods

18. **test_config_map_fields_in_metrics_vf** (VF version)
Input: VF NetworkConfig objects; configmap.yaml containing list of expected NIC metric field names
Action: filter VF configs and VF pods; filter expected fields to only RDMA_ and ETH_ fields; fetch metrics; normalize PRI field names; validate filtered fields present
Expected outcome: RDMA_ and ETH_ metric fields from configmap.yaml NICConfig.Fields present in VF metrics; skip if no VF configs/pods

19. **test_lif_qp_sum_matches_debug_qp_pf** (PF only)
Input: Non-VF NetworkConfig objects with nodePort configured; Running PF workload pods
Action: filter non-VF configs and PF pods; fetch `/metrics` and parse all `lif_qp_*_total` metrics with labels and values; fetch `/metrics?debug=qp` and parse per-QP metrics; map QP metric names to LIF names (`qp_X` → `lif_qp_X_total`); group per-QP values by labels (excluding `qp_id`) and sum; compare each LIF total to its QP sum within float tolerance
Expected outcome: every `lif_qp_*_total` metric value matches the sum of corresponding per-QP values; skip if no PF configs/pods or no lif_qp metrics found; fail with details on mismatches
QP metrics checked (dynamically discovered, mapped as `lif_qp_<name>_total` ↔ `qp_<name>`):
  - **QP_SQ_REQ_TX_***: `num_packet`, `num_send_msgs_with_rke`, `num_local_ack_timeouts`, `rnr_timeout`, `times_sq_drained`, `num_cnp_sent`
  - **QP_SQ_REQ_RX_***: `num_packet`, `num_pkts_with_ecn_marking`
  - **QP_SQ_QCN_***: `curr_byte_counter`, `num_byte_counter_expired`, `num_timer_expired`, `num_alpha_timer_expired`, `num_cnp_rcvd`, `num_cnp_processed`
  - **QP_RQ_RSP_TX_***: `num_packet`, `rnr_error`, `num_sequence_error`, `num_rp_byte_thres_hit`, `num_rp_max_rate_hit`
  - **QP_RQ_RSP_RX_***: `num_packet`, `num_send_msgs_with_rke`, `num_pkts_with_ecn_marking`, `num_cnps_received`, `max_recirc_exceeded_drop`, `num_mem_window_invalid`, `num_dupl_with_wr_send_opc`, `num_dupl_read_backtrack`, `num_dupl_read_atomic_drop`
  - **QP_RQ_QCN_***: `curr_byte_counter`, `num_byte_counter_expired`, `num_timer_expired`, `num_alpha_timer_expired`, `num_cnp_rcvd`, `num_cnp_processed`

20. **test_metrics_change_after_traffic_pf** (PF version)
Input: Non-VF NetworkConfig CRs with nodePort; Running PF workload pods
Action: filter non-VF configs and PF pods; pull metrics snapshot before IB traffic; run IB traffic; pull metrics snapshot after; diff the two snapshots using parse_all_metrics/diff_metrics
Expected outcome: at least one metric value changed after traffic; skip if no PF configs/pods; fail if all metrics unchanged

21. **test_metrics_change_after_traffic_vf** (VF version)
Input: VF NetworkConfig CRs (vf- prefix) with nodePort; Running VF workload pods
Action: filter VF configs and VF pods; pull metrics snapshot before IB traffic; run IB traffic; pull metrics snapshot after; diff the two snapshots
Expected outcome: at least one metric value changed after traffic; skip if no VF configs/pods; fail if all metrics unchanged

22. **test_debug_qp_endpoint_has_no_qp_stats_vf** (VF only)
Input: VF NetworkConfig CRs (vf- prefix) with nodePort; Running VF workload pods
Action: filter VF configs and VF pods; fetch `/metrics?debug=qp`; check for per-QP metric lines (metrics with `qp_id` label)
Expected outcome: no per-QP metrics returned for VF workloads (QP stats are PF-only); skip if no VF configs/pods; fail if per-QP metrics found

23. **test_metrics_with_zero_replicas_pf** (PF version)
Input: Non-VF NetworkConfig CRs with nodePort; PF workload Deployments in default namespace; configmap.yaml with NICConfig.Fields
Action: filter non-VF configs; find PF workload Deployment; scale replicas to 0; wait for pods to terminate; fetch `/metrics` and `/metrics?debug=qp`; validate all configmap fields still present; scale back to 1 replica; wait for pods to be Running
Expected outcome: all configmap metric fields present even with 0 workload replicas; workloads healthy after scale-back; skip if no PF configs/deployments

24. **test_metrics_with_zero_replicas_vf** (VF version)
Input: VF NetworkConfig CRs (vf- prefix) with nodePort; VF workload Deployments in default namespace; configmap.yaml with NICConfig.Fields
Action: filter VF configs; find VF workload Deployment; scale replicas to 0; wait for pods to terminate; fetch `/metrics`; validate RDMA_ and ETH_ configmap fields still present; scale back to 1 replica; wait for pods to be Running
Expected outcome: RDMA_ and ETH_ configmap metric fields present even with 0 workload replicas; workloads healthy after scale-back; skip if no VF configs/deployments

### test_network_operator_rbac_metrics_exporter.py

**Test Separation:** RBAC tests are separated into PF (Physical Function) and VF (Virtual Function) versions. PF tests filter for non-VF NetworkConfigs and pods (no vf- prefix), while VF tests filter for VF NetworkConfigs and pods (vf- prefix required). Each version skips if no matching configs/pods are found.

1. **test_rbac_disabled_metrics_fail_pf** (PF version)
Input: Non-VF NetworkConfig CRs; Running PF workload pods
Action: filter non-VF configs; patch spec.metricsExporter.rbacConfig.enable=false; run IB traffic in PF pods; attempt to fetch metrics using mTLS certificates via curl_metrics_from_local
Expected outcome: metrics fetch fails or returns no valid Prometheus data for PF workloads (RBAC disabled means mTLS not enforced); test fails if metrics successfully retrieved; skip if no PF configs/pods

2. **test_rbac_disabled_metrics_fail_vf** (VF version)
Input: VF NetworkConfig CRs (vf- prefix); Running VF workload pods
Action: filter VF configs; patch spec.metricsExporter.rbacConfig.enable=false; run IB traffic in VF pods; attempt to fetch metrics using mTLS certificates via curl_metrics_from_local
Expected outcome: metrics fetch fails or returns no valid Prometheus data for VF workloads (RBAC disabled means mTLS not enforced); test fails if metrics successfully retrieved; skip if no VF configs/pods

3. **test_rbac_node_port_pf** (PF version)
Input: Non-VF NetworkConfig CRs with default nodePort; mTLS certificates (client.crt, client.key, ca.crt) in LOCAL_CERT_DIR; Running PF workload pods
Action: filter non-VF configs and PF pods; enable metrics exporter with RBAC (spec.metricsExporter.rbacConfig.enable=true, clientCAConfigMap.name="client-ca"); run IB traffic; use curl_metrics_from_local to fetch metrics using mTLS from local machine
Expected outcome: metrics successfully retrieved with mTLS authentication for PF workloads; test fails if certificates missing or metrics unreachable; skip if no PF configs/pods

4. **test_rbac_node_port_vf** (VF version)
Input: VF NetworkConfig CRs (vf- prefix) with default nodePort; mTLS certificates in LOCAL_CERT_DIR; Running VF workload pods
Action: filter VF configs and VF pods; enable metrics exporter with RBAC; run IB traffic; use curl_metrics_from_local to fetch metrics using mTLS from local machine
Expected outcome: metrics successfully retrieved with mTLS authentication for VF workloads; test fails if certificates missing or metrics unreachable; skip if no VF configs/pods

5. **test_rbac_node_port_custom_port_pf** (PF version)
Input: Non-VF NetworkConfig CRs; mTLS certificates in LOCAL_CERT_DIR; Running PF workload pods
Action: filter non-VF configs and PF pods; patch spec.metricsExporter.nodePort to 32521; enable RBAC; run IB traffic; fetch metrics using mTLS; restore originals
Expected outcome: metrics successfully retrieved from custom port 32521 with mTLS for PF workloads; originals restored; test fails if patches fail or metrics unreachable; skip if no PF configs/pods

6. **test_rbac_node_port_custom_port_vf** (VF version)
Input: VF NetworkConfig CRs (vf- prefix); mTLS certificates in LOCAL_CERT_DIR; Running VF workload pods
Action: filter VF configs and VF pods; patch spec.metricsExporter.nodePort to 32520; enable RBAC; run IB traffic; fetch metrics using mTLS; restore originals
Expected outcome: metrics successfully retrieved from custom port 32520 with mTLS for VF workloads; originals restored; test fails if patches fail or metrics unreachable; skip if no VF configs/pods

7. **test_rbac_source_port_pf** (PF version)
Input: Non-VF NetworkConfig CRs with spec.metricsExporter.port (source port) configured; mTLS certificates in LOCAL_CERT_DIR; Running PF workload pods
Action: filter non-VF configs and PF pods; enable RBAC; run IB traffic; fetch metrics using curl_metrics_from_local with source_port parameter (adds --local-port to curl)
Expected outcome: metrics successfully retrieved using configured source port with mTLS for PF workloads; test fails if source port not configured or metrics unreachable; skip if no PF configs/pods

8. **test_rbac_source_port_vf** (VF version)
Input: VF NetworkConfig CRs (vf- prefix) with spec.metricsExporter.port (source port) configured; mTLS certificates in LOCAL_CERT_DIR; Running VF workload pods
Action: filter VF configs and VF pods; enable RBAC; run IB traffic; fetch metrics using curl_metrics_from_local with source_port parameter
Expected outcome: metrics successfully retrieved using configured source port with mTLS for VF workloads; test fails if source port not configured or metrics unreachable; skip if no VF configs/pods

9. **test_rbac_source_port_custom_pf** (PF version)
Input: Non-VF NetworkConfig CRs; mTLS certificates in LOCAL_CERT_DIR; Running PF workload pods
Action: filter non-VF configs and PF pods; patch spec.metricsExporter.port=2001; enable RBAC; verify source port is 2001; fetch metrics using curl_metrics_from_local with source_port=2001; restore originals
Expected outcome: metrics successfully retrieved using custom source port 2001 with mTLS for PF workloads; originals restored; test fails if source port mismatch or metrics unreachable; skip if no PF configs/pods

10. **test_rbac_source_port_custom_vf** (VF version)
Input: VF NetworkConfig CRs (vf- prefix); mTLS certificates in LOCAL_CERT_DIR; Running VF workload pods
Action: filter VF configs and VF pods; patch spec.metricsExporter.port=2001; enable RBAC; verify source port is 2001; fetch metrics using curl_metrics_from_local with source_port=2001; restore originals
Expected outcome: metrics successfully retrieved using custom source port 2001 with mTLS for VF workloads; originals restored; test fails if source port mismatch or metrics unreachable; skip if no VF configs/pods

11. **test_rbac_disable_https_true_metrics_fail_pf** (PF version)
Input: Non-VF NetworkConfig CRs; mTLS certificates in LOCAL_CERT_DIR; Running PF workload pods
Action: filter non-VF configs and PF pods; patch spec.metricsExporter.rbacConfig.enable=True and disableHttps=True; run IB traffic; attempt to fetch metrics using mTLS via curl_metrics_from_local with HTTPS
Expected outcome: metrics fetch fails for PF workloads (disableHttps=True means HTTPS is disabled, so HTTPS requests should fail); test fails if metrics successfully retrieved; skip if no PF configs/pods

12. **test_rbac_disable_https_false_metrics_succeed_pf** (PF version)
Input: Non-VF NetworkConfig CRs; mTLS certificates in LOCAL_CERT_DIR; Running PF workload pods
Action: filter non-VF configs and PF pods; patch spec.metricsExporter.rbacConfig.enable=True and disableHttps=False; run IB traffic; fetch metrics using mTLS via curl_metrics_from_local with HTTPS
Expected outcome: metrics fetch succeeds for PF workloads (disableHttps=False means HTTPS is enabled); test fails if metrics fetch fails or returns invalid data; skip if no PF configs/pods

13. **test_rbac_disable_https_true_metrics_fail_vf** (VF version)
Input: VF NetworkConfig CRs (vf- prefix); mTLS certificates in LOCAL_CERT_DIR; Running VF workload pods
Action: filter VF configs and VF pods; patch spec.metricsExporter.rbacConfig.enable=True and disableHttps=True; run IB traffic; attempt to fetch metrics using mTLS via curl_metrics_from_local with HTTPS
Expected outcome: metrics fetch fails for VF workloads (disableHttps=True means HTTPS is disabled); test fails if metrics successfully retrieved; skip if no VF configs/pods

14. **test_rbac_disable_https_false_metrics_succeed_vf** (VF version)
Input: VF NetworkConfig CRs (vf- prefix); mTLS certificates in LOCAL_CERT_DIR; Running VF workload pods
Action: filter VF configs and VF pods; patch spec.metricsExporter.rbacConfig.enable=True and disableHttps=False; run IB traffic; fetch metrics using mTLS via curl_metrics_from_local with HTTPS
Expected outcome: metrics fetch succeeds for VF workloads (disableHttps=False means HTTPS is enabled); test fails if metrics fetch fails or returns invalid data; skip if no VF configs/pods

### test_network_operator_node_labeller.py

**Test Separation:** Node labeller tests are separated into PF (Physical Function) and VF (Virtual Function) versions. PF tests filter for non-VF NetworkConfigs (no vf- prefix), while VF tests filter for VF NetworkConfigs (vf- prefix required). Tests verify node labels are properly managed based on enableNodeLabeller setting.

1. **test_disable_node_labeller_removes_labels_pf** (PF version)
Input: Non-VF NetworkConfig CRs in kube-amd-network; nodes matching NetworkConfig selectors
Action: filter non-VF configs; save originals; collect initial node labels (amd.com/nic.driver-name, amd.com/nic.driver-version, amd.com/nic.product-name); patch spec.devicePlugin.enableNodeLabeller=False; wait 30s for reconciliation; verify labels removed from nodes; restore originals
Expected outcome: node labeller labels successfully removed from PF nodes; originals restored; test fails if labels still present after disabling; skip if no PF configs/nodes

2. **test_enable_node_labeller_adds_labels_pf** (PF version)
Input: Non-VF NetworkConfig CRs in kube-amd-network; nodes matching NetworkConfig selectors
Action: filter non-VF configs; save originals; patch spec.devicePlugin.enableNodeLabeller=True; wait 30s for reconciliation; verify labels present on nodes (amd.com/nic.driver-name, amd.com/nic.driver-version, amd.com/nic.product-name); restore originals
Expected outcome: node labeller labels successfully added to PF nodes; originals restored; test fails if labels missing after enabling; skip if no PF configs/nodes

3. **test_disable_node_labeller_removes_labels_vf** (VF version)
Input: VF NetworkConfig CRs (vf- prefix) in kube-amd-network; nodes matching NetworkConfig selectors
Action: filter VF configs; save originals; collect initial node labels; patch spec.devicePlugin.enableNodeLabeller=False; wait 30s for reconciliation; verify labels removed from nodes; restore originals
Expected outcome: node labeller labels successfully removed from VF nodes; originals restored; test fails if labels still present after disabling; skip if no VF configs/nodes

4. **test_enable_node_labeller_adds_labels_vf** (VF version)
Input: VF NetworkConfig CRs (vf- prefix) in kube-amd-network; nodes matching NetworkConfig selectors
Action: filter VF configs; save originals; patch spec.devicePlugin.enableNodeLabeller=True; wait 30s for reconciliation; verify labels present on nodes; restore originals
Expected outcome: node labeller labels successfully added to VF nodes; originals restored; test fails if labels missing after enabling; skip if no VF configs/nodes

## Running the tests 
### Use set_env.py to automatically copy kubeconfig and certs
python set_env.py master

### Run all tests in a specific file
pytest -q test_network_operator_metrics_exporter.py
pytest -q test_network_operator_rbac_metrics_exporter.py

### Run only PF (Physical Function) tests from metrics exporter file
# Run all 9 PF test functions (_pf suffix)
pytest -q test_network_operator_metrics_exporter.py -k "_pf"

### Run only VF (Virtual Function) tests from metrics exporter file
# Run all 9 VF test functions (_vf suffix)
pytest -q test_network_operator_metrics_exporter.py -k "_vf"

### Run only PF (Physical Function) RBAC tests
# Run all 7 PF RBAC test functions (_pf suffix)
pytest -q test_network_operator_rbac_metrics_exporter.py -k "_pf"

### Run only VF (Virtual Function) RBAC tests
# Run all 7 VF RBAC test functions (_vf suffix)
pytest -q test_network_operator_rbac_metrics_exporter.py -k "_vf"

### Run only PF (Physical Function) node labeller tests
# Run all 2 PF node labeller test functions (_pf suffix)
pytest -q test_network_operator_node_labeller.py -k "_pf"

### Run only VF (Virtual Function) node labeller tests
# Run all 2 VF node labeller test functions (_vf suffix)
pytest -q test_network_operator_node_labeller.py -k "_vf"

### Run cross-workload IB traffic test
pytest -q test_network_operator_metrics_exporter.py::test_ib_traffic_across_workloads

### Run specific PF or VF test functions
pytest -q test_network_operator_metrics_exporter.py::test_ib_traffic_and_pull_metrics_pf
pytest -q test_network_operator_metrics_exporter.py::test_ib_traffic_and_pull_metrics_vf
pytest -q test_network_operator_metrics_exporter.py::test_update_nodeport_and_verify_metrics_pull_pf
pytest -q test_network_operator_metrics_exporter.py::test_disable_metrics_exporter_and_verify_no_metrics_vf
pytest -q test_network_operator_rbac_metrics_exporter.py::test_rbac_node_port_pf
pytest -q test_network_operator_rbac_metrics_exporter.py::test_rbac_node_port_custom_port_vf
pytest -q test_network_operator_node_labeller.py::test_disable_node_labeller_removes_labels_pf
pytest -q test_network_operator_node_labeller.py::test_enable_node_labeller_adds_labels_vf

### Run multiple specific tests using pattern matching
# Run all "pull_metrics" tests for PF only
pytest -q test_network_operator_metrics_exporter.py -k "pull_metrics and _pf"

# Run all "cluster_ip" tests for VF only
pytest -q test_network_operator_metrics_exporter.py -k "cluster_ip and _vf"

# Run all nodeport-related tests for both PF and VF
pytest -q test_network_operator_metrics_exporter.py -k "nodeport"

# Run all RBAC disabled tests for both PF and VF
pytest -q test_network_operator_rbac_metrics_exporter.py -k "disabled"

# Run all custom port RBAC tests for PF only
pytest -q test_network_operator_rbac_metrics_exporter.py -k "custom_port and _pf"

### List of metrics exporter general tests (not PF/VF specific):
- test_all_pods_running
- test_ib_traffic_across_workloads

### List of metrics exporter PF tests (19 tests total):
- test_ib_traffic_and_pull_metrics_pf
- test_update_nodeport_and_verify_metrics_pull_pf
- test_disable_metrics_exporter_and_verify_no_metrics_pf
- test_out_of_range_nodeport_pf
- test_pull_metrics_using_source_port_pf
- test_default_source_port_cluster_ip_pf
- test_custom_source_port_cluster_ip_pf
- test_config_map_fields_in_metrics_pf
- test_host_network_false_metrics_access_pf
- test_custom_configmap_metrics_port_pf
- test_custom_configmap_metrics_prefix_pf
- test_custom_configmap_metrics_labels_pf
- test_remove_eth_fields_pf
- test_replace_first_three_fields_pf
- test_empty_fields_array_pf
- test_remove_labels_label_distribution_pf
- test_lif_qp_sum_matches_debug_qp_pf
- test_metrics_change_after_traffic_pf
- test_metrics_with_zero_replicas_pf

### List of metrics exporter VF tests (19 tests total):
- test_ib_traffic_and_pull_metrics_vf
- test_update_nodeport_and_verify_metrics_pull_vf
- test_disable_metrics_exporter_and_verify_no_metrics_vf
- test_out_of_range_nodeport_vf
- test_pull_metrics_using_source_port_vf
- test_default_source_port_cluster_ip_vf
- test_custom_source_port_cluster_ip_vf
- test_config_map_fields_in_metrics_vf
- test_host_network_false_metrics_access_vf
- test_custom_configmap_metrics_port_vf
- test_custom_configmap_metrics_prefix_vf
- test_custom_configmap_metrics_labels_vf
- test_remove_eth_fields_vf
- test_replace_first_three_fields_vf
- test_empty_fields_array_vf
- test_remove_labels_label_distribution_vf
- test_metrics_change_after_traffic_vf
- test_debug_qp_endpoint_has_no_qp_stats_vf
- test_metrics_with_zero_replicas_vf

### List of RBAC PF tests (7 tests total):
- test_rbac_disabled_metrics_fail_pf
- test_rbac_node_port_pf
- test_rbac_node_port_custom_port_pf
- test_rbac_source_port_pf
- test_rbac_source_port_custom_pf
- test_rbac_disable_https_true_metrics_fail_pf
- test_rbac_disable_https_false_metrics_succeed_pf

### List of RBAC VF tests (7 tests total):
- test_rbac_disabled_metrics_fail_vf
- test_rbac_node_port_vf
- test_rbac_node_port_custom_port_vf
- test_rbac_source_port_vf
- test_rbac_source_port_custom_vf
- test_rbac_disable_https_true_metrics_fail_vf
- test_rbac_disable_https_false_metrics_succeed_vf

### List of node labeller PF tests (2 tests total):
- test_disable_node_labeller_removes_labels_pf
- test_enable_node_labeller_adds_labels_pf

### List of node labeller VF tests (2 tests total):
- test_disable_node_labeller_removes_labels_vf
- test_enable_node_labeller_adds_labels_vf

### Run specific tests from test_network_operator_rbac_metrics_exporter.py
pytest -q test_network_operator_rbac_metrics_exporter.py::test_rbac_disabled_metrics_fail
pytest -q test_network_operator_rbac_metrics_exporter.py::test_rbac_node_port
pytest -q test_network_operator_rbac_metrics_exporter.py::test_rbac_node_port_custom_port
pytest -q test_network_operator_rbac_metrics_exporter.py::test_rbac_source_port
pytest -q test_network_operator_rbac_metrics_exporter.py::test_rbac_source_port_custom

### Run throttle operand update tests
pytest -q test_update_throttle_operand.py

### Run specific throttle tests
pytest -q test_update_throttle_operand.py::test_update_throttle_operator
pytest -q test_update_throttle_operand.py::test_update_throttle_device_plugin_image
pytest -q test_update_throttle_operand.py::test_update_throttle_metrics_exporter_image
pytest -q test_update_throttle_operand.py::test_update_throttle_cni_plugin_image

### Run all tests in the directory
pytest -q

---

## Known Issues & Fixes

### Python Dict Format vs JSON Format (Fixed)

**Issue:** The `nicctl` commands return output in Python dictionary format (single quotes) instead of proper JSON (double quotes).

**Example:**
```python
# nicctl output (Python dict format - single quotes)
{'nic': [{'id': '42424650-4c32-3530-3130-303937000000', ...}]}

# Expected JSON format (double quotes)
{"nic": [{"id": "42424650-4c32-3530-3130-303937000000", ...}]}
```

**Solution:** The utility functions in `util.py` have been updated to handle both formats:
- `is_valid_json()` - Now uses `ast.literal_eval()` to accept Python dict format when JSON parsing fails
- `extract_nic_ids()` - Parses both JSON and Python dict format, tries JSON first then falls back to Python dict
- `extract_lif_ids()` - Parses both JSON and Python dict format with nested structure support

### Nested JSON Structure with LIF in spec.id (Fixed)

**Issue:** The `nicctl show lif` command returns nested structure with LIF IDs located in `spec.id`:
```python
{'nic': [{'id': '42424650-...', 'lif': [{'spec': {'id': '43000070-...'}, 'status': {...}}]}]}
```

**Solution:** Updated `extract_lif_ids()` to:
- Handle nested `nic` → `lif` → `spec` → `id` structure
- Check for ID in both `spec.id` (preferred) and direct `id` fields
- Support multiple NICs each with multiple LIFs
- Iterate through all possible key variations: `"nic"`, `"nics"`, `"cards"` for NIC level and `"lif"`, `"lifs"`, `"interfaces"` for LIF level

### Missing "nic" Key Support (Fixed)

**Issue:** Parser was only checking for `"cards"`, `"nics"` (plural), `"devices"` keys but the actual output uses `"nic"` (singular).

**Solution:** Added `"nic"` as the first key to check in both `extract_nic_ids()` and `extract_lif_ids()` functions, making it the primary key to search for.

### Kubernetes "Defaulted container" Warning (Fixed)

**Issue:** When executing commands in multi-container pods, Kubernetes adds a warning line like:
```
Defaulted container "device-plugin" out of: device-plugin, driver-init (init)
```

**Solution:** The `exec_nicctl_command()` function automatically strips these warning lines from the output before validation.

---

## Debugging Tips

### Enable Debug Logging
```bash
pytest test_network_operator_nicctl.py -v -s --log-cli-level=DEBUG
```

### View Raw Output
The tests log raw and cleaned output from `nicctl` commands for debugging purposes. Check the test logs to see:
- Raw output including Kubernetes warning messages
- Cleaned output after removing "Defaulted container" warnings
- JSON/Python dict parsing attempts and results
- Extracted NIC IDs and LIF IDs

### Common Test Failures
1. **"Output is not valid JSON"** - Check if output format has changed, verify `is_valid_json()` handles the format
2. **"Could not extract NIC IDs"** - Verify the JSON/dict structure matches expected keys (`"nic"`, `"cards"`, `"nics"`)
3. **"Could not extract LIF IDs"** - Verify LIF data is in `spec.id` or direct `id` field
4. **"No PF/VF pods found"** - Expected if testing environment doesn't have that pod type

---
pytest -q .
