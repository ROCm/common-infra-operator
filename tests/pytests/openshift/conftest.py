#!/usr/bin/python3

'''
 Copyright (c) Advanced Micro Devices, Inc. All rights reserved.

 Licensed under the Apache License, Version 2.0 (the \"License\");
 you may not use this file except in compliance with the License.
 You may obtain a copy of the License at

      http://www.apache.org/licenses/LICENSE-2.0

 Unless required by applicable law or agreed to in writing, software
 distributed under the License is distributed on an \"AS IS\" BASIS,
 WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 See the License for the specific language governing permissions and
 limitations under the License.
'''

import pdb
import pytest
import os
import logging
import time
from lib import common
import lib.k8_util as k8_util
import lib.olm_util as olm_util
import lib.npd_util as npd_util
import lib.autoremediation_util as anr_util
from lib.util import K8Helper

Logger = logging.getLogger("k8.conftest")

@pytest.fixture(scope="session")
def inbox_driver_skip(environment):
    if environment.amdgpu_driver_spec["driver-deployment"] == "inbox":
        pytest.skip("Using inbox amdgpu driver - skip")
    return

@pytest.fixture(scope="session")
def gpu_operator_release_name(environment):
    return "amd-gpu-operator"

@pytest.fixture(scope="session", autouse=True)
def init_testbed(request, gpu_cluster, gpu_operator_release_name, environment, suite_namespaces):
    global Logger
    all_namespaces = list(suite_namespaces)

    Logger.info(f"Namespaces for secret initialization: {all_namespaces}")

    def _cleanup_steps():
        # cleanup
        K8Helper.delete_debug_pods(all_namespaces + ["default"])

        # remove gpu-operator helm-chart
        if hasattr(environment, "gpu_operator_namespace"):
            # Force-delete any DeviceConfigs (strips finalizers from stale CRs left by canceled runs)
            k8_util.k8_force_delete_all_deviceconfigs(environment.gpu_operator_namespace)

            # Check for subscriptions - nfd, kernel-module-management
            ret_code, subscriptions, ret_stderr = k8_util.k8_list_subscriptions()
            K8Helper.triage(environment, (ret_code == 0),
                            f"Failed to collect subscriptions from openshift-cluster, error {ret_stderr}")
            mandatory_subscriptions = ["nfd", "kernel-module-management"]
            for item in mandatory_subscriptions:
                found = next((sub for sub in subscriptions if sub['spec']['name'] == item), None)
                K8Helper.triage(environment, (found != None), f"Failed to find subscription {item}")

            # Force-clean all OLM artifacts (handles stale CSVs, CRDs, finalizers from canceled runs)
            olm_util.olm_force_cleanup(gpu_cluster, gpu_operator_release_name, environment.gpu_operator_namespace)

        # Remove stale labels and taints from nodes (remediating, metricsexporter health, driver-upgrade taints)
        k8_util.k8_cleanup_stale_node_state()

    Logger.info("Cleanup before starting test session")
    _cleanup_steps()

    # Init k8 cluster
    if not k8_util.k8_init_cluster(gpu_cluster, all_namespaces):
        pytest.fail("k8_init_cluster failed — could not create pull secrets. Aborting session.")

    # Ensure docker.io credentials are in the global pull secret so OLM-deployed
    # controller manager pods on control plane nodes can pull docker.io/rocm/gpu-operator
    # without hitting Docker Hub's unauthenticated rate limit. Idempotent: no-op on
    # clusters that already have the credentials (~1s check). On a new cluster this
    # fires once and MCO rolls out the updated config alongside the amdgpu blacklist below.
    ret_code, _, ret_stderr = k8_util.k8_ensure_global_pull_secret(gpu_cluster)
    K8Helper.triage(environment, ret_code == 0,
                    f"Failed to ensure docker.io credentials in global pull secret: {ret_stderr}")

    # Grant KMM service accounts image-pull AND image-push rights on operator namespaces.
    #
    # On OpenShift, driver images (amdgpu AND ionic) are built on-cluster and pushed to the
    # internal registry (image-registry.openshift-image-registry.svc:5000). KMM's pull and
    # build pods run as service accounts from openshift-kmm, which have no access to the
    # operator namespace's internal registry by default, causing:
    #   - Pull pod: "authentication required" (needs system:image-puller)
    #   - Build pod: "Failed to push image: authentication required" (needs system:image-builder)
    #
    # Both namespaces are always covered regardless of which sanity suite is running:
    #   openshift-amd-gpu     — amdgpu driver (GPU operator)
    #   openshift-amd-network — ionic/RDMA driver (network operator)
    #
    # Root cause: PR#76 switched from runner-hosted registry (anonymous, no auth) to
    # internal registry (requires RBAC). This was never needed before.
    #
    # Idempotent — rolebindings persist across runs; existing bindings are silently skipped.
    _KMM_OPERATOR_NAMESPACES = [
        environment.gpu_operator_namespace,      # openshift-amd-gpu
        environment.network_operator_namespace,  # openshift-amd-network
    ]
    # Cross-namespace grants: KMM SAs in openshift-kmm → operator namespaces.
    # Use distinct names (not "system:image-puller") to avoid colliding with any
    # pre-existing RoleBinding of that name, which would silently swallow the 409.
    # (sa_name, rb_name, cluster_role)
    _KMM_CROSS_NS_RBAC = [
        ("kmm-operator-module-loader", "kmm-module-loader-image-puller",  "system:image-puller"),
        ("kmm-operator-controller",    "kmm-controller-image-puller",     "system:image-puller"),
        ("kmm-operator-controller",    "kmm-controller-image-builder",    "system:image-builder"),
    ]
    for namespace in _KMM_OPERATOR_NAMESPACES:
        # Ensure namespace exists (k8_init_cluster may not have created it if it's
        # not in suite_namespaces for this particular run)
        k8_util.k8_create_namespace(namespace)
        for sa_name, rb_name, cluster_role in _KMM_CROSS_NS_RBAC:
            ret_code, _, _ = k8_util.k8_create_namespaced_role_binding(
                rb_name=rb_name,
                namespace=namespace,
                cluster_role_name=cluster_role,
                sa_namespace="openshift-kmm",
                sa_name=sa_name,
            )
            if ret_code != 0:
                Logger.warn(f"Failed to grant {cluster_role} to openshift-kmm/{sa_name} in {namespace}")

        # Grant system:image-builder to the local builder SA in each operator namespace.
        #
        # KMM uses OpenShift's Build API: the Build object is created in the operator
        # namespace, so the build pod runs as <operator-namespace>/builder (not as an
        # openshift-kmm SA). Normally `oc new-project` bootstraps this RoleBinding, but
        # our namespaces are created via the Python API (kubectl-equivalent), which skips
        # that bootstrapping — leaving builder with no push rights on the internal registry.
        ret_code, _, _ = k8_util.k8_create_namespaced_role_binding(
            rb_name="builder-image-builder",
            namespace=namespace,
            cluster_role_name="system:image-builder",
            sa_namespace=namespace,
            sa_name="builder",
        )
        if ret_code != 0:
            Logger.warn(f"Failed to grant system:image-builder to {namespace}/builder in {namespace}")

        # Inject internal-registry credentials into docker-amdpsdo-auth.
        #
        # The build pod's output.pushSecret is set to docker-amdpsdo-auth (the GPU operator
        # propagates the controller SA's imagePullSecrets as the KMM Build's push secret).
        # docker-amdpsdo-auth only has Docker Hub entries; it has no credentials for
        # image-registry.openshift-image-registry.svc:5000, causing "authentication required"
        # on push — introduced by PR#76 (switched from unauthenticated runner registry to
        # OpenShift internal registry).
        #
        # Fix: merge the builder SA's auto-generated builder-dockercfg-* OAuth token (valid for
        # the internal registry) into each docker-registry secret in this namespace.
        for secret_entry in gpu_cluster.k8_secrets.get("secrets", []):
            if secret_entry.get("type") == "docker-registry":
                ret_code, _, _ = k8_util.k8_inject_internal_registry_creds(
                    namespace, secret_entry["name"])
                if ret_code != 0:
                    Logger.warn(f"Failed to inject internal registry creds into "
                                f"{secret_entry['name']} in {namespace}")

    blacklist_enable = True
    if environment.amdgpu_driver_spec["driver-deployment"] == "inbox":
        Logger.info("Using inbox driver - remove blacklist file")
        blacklist_enable = False

    ret_code, ret_stdout, ret_stderr = olm_util.olm_manage_amdgpu_driver_blacklist(enable = blacklist_enable,
                                                                                   is_mini_kube_cluster = gpu_cluster.is_mini_kube())
    K8Helper.triage(environment, (ret_code == 0),
                    f"Failed to {'enable' if blacklist_enable else 'disable'} amdgpu_driver_blacklist, {ret_stdout}, error: {ret_stderr}")
    status = k8_util.k8_wait_for_cluster_ready(gpu_cluster.is_mini_kube())
    K8Helper.triage(environment, (status == 0),
                        f"Cluster is not Ready after amdgpu blacklist is {'enable' if blacklist_enable else 'disable'}")

    yield
    Logger.info("Cleanup after starting test session")
    _cleanup_steps()
    return

@pytest.fixture(scope="session")
def images(all_images):
    return all_images.get('gpu-operator', {})

@pytest.fixture(scope="module")
def gpu_operator_install(gpu_cluster, gpu_operator_release_name, all_images, environment):
    global Logger
    # Not the 'images' fixture: operator suites (e.g. network-operator) override it with their own section.
    images = all_images.get('gpu-operator', {})

    # cleanup
    devcfg_map = k8_util.k8_get_deviceconfigs_info(environment.gpu_operator_namespace)
    for devcfg_name, _ in devcfg_map.items():
        ret_code, ret_stdout, ret_stderr = k8_util.k8_delete_deviceconfig_cr(environment.gpu_operator_namespace, devcfg_name)
        if ret_code != 0:
            Logger.error(f"Failed to delete deviceconfig name: {devcfg_name}, error : {ret_stderr}")
    time.sleep(10)

    # Force-clean all OLM artifacts before fresh install (handles partial/broken prior installs)
    olm_util.olm_force_cleanup(gpu_cluster, gpu_operator_release_name, environment.gpu_operator_namespace)

    if images.get('gpu-operator.olm-subscription'):
        # OLM Subscription path — install from certified-operators catalog
        ret_code, ret_stdout, ret_stderr = olm_util.olm_subscription_install(
            namespace=environment.gpu_operator_namespace,
            catalog=images['gpu-operator.olm-subscription.catalog'],
            channel=images['gpu-operator.olm-subscription.channel'],
            package=images['gpu-operator.olm-subscription.package'],
            csv=images['gpu-operator.olm-subscription.csv'],
        )
        K8Helper.triage(environment, ret_code == 0,
                        f"Failed to install via OLM Subscription: {ret_stderr}")
    else:
        # operator-sdk run bundle path (nightly builds)
        opts = {}
        url = images['gpu-operator.olm-bundle']
        if images.get("gpu-operator.olm-bundle.secret", None):
            opts["pull-secret-name"] = images["gpu-operator.olm-bundle.secret"]

        ret_code, ret_stdout, ret_stderr = olm_util.olm_install(gpu_cluster, url, environment.gpu_operator_namespace, **opts)
        time.sleep(30)
        if ret_code != 0:
            Logger.debug(f"Expected failure to install {gpu_operator_release_name}, stdout: {ret_stdout}, error: {ret_stderr}")

            # Patch default service-account for secret defined
            ret_code, ret_stdout, ret_stderr = olm_util.patch_secrets(gpu_cluster, environment.gpu_operator_namespace)
            K8Helper.triage(environment, (ret_code == 0), f"Failed to update Openshift serviceaccount with supplied secrets")
            ret_code = k8_util.k8_delete_all_pods_with_name_pattern(environment.gpu_operator_namespace,
                                                                    "amd-gpu-operator-controller-manager")
            K8Helper.triage(environment, (ret_code == 0), f"Failed to restart amd-gpu-operator-controller-manager after patch secret")
            time.sleep(30)

        # Approve any Manual-approval install plans (operator-sdk sets approval=Manual by default)
        olm_util.olm_approve_install_plans(environment.gpu_operator_namespace)
        time.sleep(15)

    # Verify CRD is registered and CSV reached Succeeded before running any tests
    healthy = olm_util.olm_verify_healthy(environment.gpu_operator_namespace, gpu_operator_release_name)
    K8Helper.triage(environment, healthy,
                    "OLM install unhealthy: deviceconfigs.amd.com CRD not registered or CSV not Succeeded")

    ret_code, subscriptions, ret_stderr = k8_util.k8_list_subscriptions()
    mandatory_subscriptions = ["nfd", "kernel-module-management", gpu_operator_release_name]
    for item in mandatory_subscriptions:
        found = next((sub for sub in subscriptions if sub['spec']['name'] == item), None)
        K8Helper.triage(environment, (found != None), f"Failed to find subscription {item}")

    # Check for PODs
    gpu_operator_pods = [
        common.PodInfo('amd-gpu-operator-controller-manager', 1, 1),
    ]
    failed_pods = k8_util.k8_check_pod_running(environment.gpu_operator_namespace, gpu_operator_pods)
    K8Helper.triage(environment, not failed_pods, f"One or more pods are not ready - {failed_pods}")
    yield
    # cleanup - remove any deviceconfigs and then gpu-operator helm-chart
    devcfg_map = k8_util.k8_get_deviceconfigs_info(environment.gpu_operator_namespace)
    for devcfg_name, _ in devcfg_map.items():
        ret_code, ret_stdout, ret_stderr = k8_util.k8_delete_deviceconfig_cr(environment.gpu_operator_namespace, devcfg_name)
        if ret_code != 0:
            Logger.error(f"Failed to delete deviceconfig name: {devcfg_name}, error : {ret_stderr}")
    time.sleep(10)

    ret_code, ret_stdout, ret_stderr = olm_util.olm_cleanup(gpu_cluster, gpu_operator_release_name, environment.gpu_operator_namespace)
    K8Helper.triage(environment, (ret_code == 0), f"Failed to uninstall {gpu_operator_release_name}, error : {ret_stderr}")
    return

@pytest.fixture(scope="session")
def network_operator_release_name():
    return "amd-network-operator"

@pytest.fixture(scope="module")
def network_operator_install(gpu_cluster, gpu_operator_install, network_operator_release_name,
                              all_images, environment):
    """Install network-operator via OLM after GPU operator pre-requisite."""
    global Logger
    images = all_images.get('network-operator', {})

    olm_util.olm_force_cleanup(gpu_cluster, network_operator_release_name,
                               environment.network_operator_namespace)

    if images.get('network-operator.olm-subscription'):
        ret_code, ret_stdout, ret_stderr = olm_util.olm_subscription_install(
            namespace=environment.network_operator_namespace,
            catalog=images['network-operator.olm-subscription.catalog'],
            channel=images['network-operator.olm-subscription.channel'],
            package=images['network-operator.olm-subscription.package'],
            csv=images['network-operator.olm-subscription.csv'],
        )
        K8Helper.triage(environment, ret_code == 0,
                        f"Failed to install via OLM Subscription: {ret_stderr}")
    else:
        opts = {}
        url = images['network-operator.olm-bundle']
        if images.get("network-operator.olm-bundle.secret", None):
            opts["pull-secret-name"] = images["network-operator.olm-bundle.secret"]

        ret_code, ret_stdout, ret_stderr = olm_util.olm_install(gpu_cluster, url,
                                                                 environment.network_operator_namespace, **opts)
        time.sleep(30)
        if ret_code != 0:
            Logger.debug(f"Expected failure to install {network_operator_release_name}, "
                         f"stdout: {ret_stdout}, error: {ret_stderr}")

            ret_code, ret_stdout, ret_stderr = olm_util.patch_secrets(
                gpu_cluster, environment.network_operator_namespace, "amd-network-operator-controller-manager")
            K8Helper.triage(environment, (ret_code == 0),
                            f"Failed to update Openshift serviceaccount with supplied secrets")
            ret_code = k8_util.k8_delete_all_pods_with_name_pattern(
                environment.network_operator_namespace,
                f"{network_operator_release_name}-controller-manager")
            K8Helper.triage(environment, (ret_code == 0),
                            f"Failed to restart {network_operator_release_name}-controller-manager after patch secret")
            time.sleep(30)

        olm_util.olm_approve_install_plans(environment.network_operator_namespace)
        time.sleep(15)

    healthy = olm_util.olm_verify_healthy(environment.network_operator_namespace,
                                          network_operator_release_name)
    K8Helper.triage(environment, healthy,
                    f"OLM install unhealthy: {network_operator_release_name} CRD not registered or CSV not Succeeded")

    network_operator_pods = [
        common.PodInfo(f'{network_operator_release_name}-controller-manager', 1, 1),
    ]
    failed_pods = k8_util.k8_check_pod_running(environment.network_operator_namespace,
                                                network_operator_pods)
    K8Helper.triage(environment, not failed_pods,
                    f"One or more pods are not ready - {failed_pods}")

    nic_node_count = len([n for n in gpu_cluster.cluster_nodes if n.is_nic_node()])
    K8Helper.watch_for_daemon_rollout(environment, environment.network_operator_namespace,
                                      nic_node_count)
    time.sleep(30)

    yield

    # Strip NodeFeatureDiscovery finalizers before uninstalling — the NFD controller
    # is removed by helm/olm, so it can no longer process foreground-deletion finalizers,
    # leaving the namespace stuck Terminating indefinitely.
    k8_util.k8_force_delete_all_node_feature_discoveries(environment.network_operator_namespace)

    ret_code, ret_stdout, ret_stderr = olm_util.olm_cleanup(gpu_cluster, network_operator_release_name,
                                                             environment.network_operator_namespace)
    K8Helper.triage(environment, (ret_code == 0),
                    f"Failed to uninstall {network_operator_release_name}, error: {ret_stderr}")
    return

@pytest.fixture(scope="module")
def deploy_npd_daemonset(gpu_cluster, environment):
    global Logger
    Logger.info("Deploy node-problem-detector with default configuration")
    npd_util.init_npd_oc(gpu_cluster, environment)
    yield
    Logger.info("Cleanup node-problem-detector")
    npd_util.fini_npd_oc(gpu_cluster, environment)
    return

@pytest.fixture(scope="module")
def argo_workflow_setup(gpu_cluster, environment, request):
    """
    Setup Argo Workflows for OpenShift ANR testing.

    This fixture:
    1. Checks if Argo is already installed (e.g., via OpenShift AI)
    2. Installs Argo Workflows (CRDs + controller) if not present
    3. Verifies installation health
    4. Cleans up after tests (optional CRD removal)

    Usage in tests:
        @pytest.fixture(scope="module")
        def deviceconfig_install(gpu_cluster, images, gpu_operator_install,
                                argo_workflow_setup, environment, request):
            # Your deviceconfig setup
            ...

    Returns:
        dict: Information about Argo installation
            - namespace: Argo namespace
            - installed_by_fixture: True if installed by this fixture
            - version: Argo version
    """
    global Logger

    argo_namespace = "argo-workflow"
    # Argo Workflows application version (for CRDs from GitHub)
    # Using v4.0.3 to match documentation: docs/autoremediation/auto-remediation.md
    argo_git_tag = "v4.0.3"
    # Argo Workflows Helm chart version (different from app version)
    # See: https://github.com/argoproj/argo-helm/releases
    # Chart v1.0.6 includes Argo Workflows v4.0.3
    chart_version = "1.0.6"
    installed_by_fixture = False

    # Step 1: Check if Argo is already fully installed (CRDs + controller)
    Logger.info("Checking for existing Argo Workflows installation")
    ret_code, info, error = anr_util.check_argo_installation_openshift()

    if ret_code == 0:
        # Both CRDs and controller are present and healthy
        Logger.info(f"Argo Workflows already installed and operational: {info}")
        argo_info = {
            "namespace": argo_namespace,
            "installed_by_fixture": False,
            "git_tag": argo_git_tag,
            "chart_version": chart_version,
            "preexisting": True
        }
    else:
        # Either CRDs or controller (or both) are missing
        Logger.info(f"Argo Workflows not fully operational: {error}")

        # Check if CRDs exist separately to decide what to install
        ret_code_crds, missing_crds = anr_util.check_argo_crds_exist()
        install_crds = (ret_code_crds != 0)  # Install CRDs if they're missing

        if install_crds:
            Logger.info(f"Installing Argo Workflows (git:{argo_git_tag}, chart:{chart_version}) - CRDs + controller")
        else:
            Logger.info(f"Argo CRDs exist but controller is missing - installing controller only")

        # Install CRDs and/or controller as needed
        ret_code, stdout, stderr = anr_util.install_argo_workflows_helm(
            namespace=argo_namespace,
            argo_git_tag=argo_git_tag,
            chart_version=chart_version,
            install_crds=install_crds  # Only install CRDs if they're missing
        )

        K8Helper.triage(environment, (ret_code == 0),
                       f"Failed to install Argo Workflows: {stderr}")

        installed_by_fixture = True
        Logger.info("Argo Workflows installation completed")

        # Wait for controller to be ready
        time.sleep(10)

        argo_info = {
            "namespace": argo_namespace,
            "installed_by_fixture": True,
            "git_tag": argo_git_tag,
            "chart_version": chart_version,
            "preexisting": False
        }

    # Step 3: Verify Argo installation
    Logger.info("Verifying Argo Workflows installation")

    # Check for workflow controller pod
    controller_pods = [
        common.PodInfo('workflow-controller', 1, 1),
    ]

    ret_code, pods = k8_util.k8_get_pods(argo_namespace)
    if ret_code == 0 and pods:
        Logger.info(f"Found {len(pods)} pod(s) in Argo namespace")
        failed_pods = k8_util.k8_check_pod_running(argo_namespace, controller_pods)
        # Fail fast if controller pods are not ready - tests depend on functional Argo
        K8Helper.triage(environment, not failed_pods,
                       f"Argo workflow controller pods are not ready: {failed_pods}")
    else:
        # No pods found or failed to get pods
        K8Helper.triage(environment, False,
                       f"Failed to find Argo workflow controller pods in namespace {argo_namespace}")

    # Verify CRDs exist
    ret_code, missing_crds = anr_util.check_argo_crds_exist()
    K8Helper.triage(environment, (ret_code == 0),
                   f"Argo CRDs missing after installation: {missing_crds}")

    Logger.info("Argo Workflows setup complete and verified")

    # Step 4: Bind the privileged SCC to the ANR workflow service account.
    # The ANR reboot step runs with hostPID/hostNetwork/privileged=true; on OpenShift
    # every pod must satisfy at least one SCC, and the default restricted-v2 disallows
    # all three.  Without this binding the reboot pod is rejected at admission.
    # See: docs/autoremediation/auto-remediation.md (currently undocumented — GPUOP-918).
    _scc_crb_name = "anr-reboot-privileged-scc"
    gpu_operator_namespace = environment.gpu_operator_namespace
    workflow_sa = anr_util.get_anr_workflow_sa(gpu_operator_namespace)
    if workflow_sa:
        Logger.info(f"Binding privileged SCC to ANR workflow SA '{workflow_sa}' in '{gpu_operator_namespace}'")
        ret_code, _, ret_stderr = k8_util.k8_create_role_binding(
            _scc_crb_name,
            gpu_operator_namespace,
            "system:openshift:scc:privileged",
            workflow_sa,
        )
        K8Helper.triage(environment, (ret_code == 0),
                        f"Failed to bind privileged SCC to '{workflow_sa}': {ret_stderr}")
        argo_info["scc_crb_name"] = _scc_crb_name
    else:
        K8Helper.triage(environment, False,
                        f"No controller-manager SA found in '{gpu_operator_namespace}'; "
                        "cannot bind privileged SCC — check that the GPU operator is installed "
                        "and running in the correct namespace")

    # Register cleanup finalizer BEFORE yield (during setup phase)
    def _cleanup_argo():
        if argo_info.get("scc_crb_name"):
            Logger.info(f"Removing privileged SCC ClusterRoleBinding '{argo_info['scc_crb_name']}'")
            k8_util.k8_delete_cluster_role_binding(argo_info["scc_crb_name"])

        if installed_by_fixture:
            Logger.info("Cleaning up Argo Workflows installed by fixture")

            # Uninstall Argo but keep CRDs for potential reuse
            # Set remove_crds=True if you want complete cleanup
            ret_code, stdout, stderr = anr_util.uninstall_argo_workflows_helm(
                namespace=argo_namespace,
                remove_crds=False  # Keep CRDs to avoid reinstalling in other tests
            )

            if ret_code != 0:
                Logger.warning(f"Failed to uninstall Argo Workflows: {stderr}")
            else:
                Logger.info("Argo Workflows cleanup completed")
        else:
            Logger.info("Skipping Argo cleanup - was pre-existing")

    request.addfinalizer(_cleanup_argo)

    yield argo_info

