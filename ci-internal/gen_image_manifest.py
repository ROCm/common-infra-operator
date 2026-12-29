# Copyright (c) Advanced Micro Devices, Inc. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

"""
gen_image_manifest.py — Generate pytest image manifest from baseline + scenario config.

Reads a scenario config YAML that references a versioned baseline (seed manifest),
resolves image tags for override components (DME, DCM), downloads helm charts and
debs from CloudFront, and writes a complete manifest for pytest --image-manifest.

Two modes:
  - nightly:     auto-detects latest date from CloudFront, or uses --date override.
                 Tag format (rocm scheme):   {version}-{rocm_version}a{date}
                 Tag format (simple scheme): {version}-{date}  (ROCm-agnostic, e.g. gpu-operator)
  - pre-release: auto-detects latest RC + build number from CloudFront (matching
                 version + rocm_version), or uses explicit image_tag pin.
                 Tag format: {version}-{rocm_version}rc{N}-{build}

Usage:
  python3 ci-internal/gen_image_manifest.py ci-internal/nightly-dme-dcm.yaml
  python3 ci-internal/gen_image_manifest.py ci-internal/nightly-dme-dcm.yaml --date 20260923
  python3 ci-internal/gen_image_manifest.py ci-internal/prerelease-10.1.0.yaml
  python3 ci-internal/gen_image_manifest.py ci-internal/prerelease-10.1.0.yaml --dry-run
"""

import argparse
import copy
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET  # nosec B405 - XML from CloudFront (trusted, HTTPS-only)
from datetime import datetime, timezone
from pathlib import Path

import yaml

CLOUDFRONT_BASE = "https://d2xt1y7cmoty0l.cloudfront.net"
DOCKERHUB_ORG = "amdpsdo"
PULL_SECRET = "docker-amdpsdo-auth"  # nosec B105 - Kubernetes secret name, not a credential

# ---------------------------------------------------------------------------
# Component catalog — maps override component names to their artifacts.
# Catalog keys under "containers" match the entry names in the baseline manifest.
# ---------------------------------------------------------------------------
COMPONENT_CATALOG = {
    "dme": {
        "s3_prefix": "device-metrics-exporter",
        "versioning": "rocm",
        "containers": {
            "device-metrics-exporter": {
                "targets": ["k8", "openshift", "standalone"],
            },
            "device-metrics-exporter-sriov": {
                "targets": ["hypervisor"],
            },
            "test-runner": {
                "targets": ["k8", "openshift"],
            },
        },
        "helm_charts": {
            "exporter": {
                "filename_template": "device-metrics-exporter-charts-{tag}.tgz",
                "targets": ["k8", "openshift"],
            },
        },
        "debs": {
            "exporter-debian-Ubuntu-22.04": {
                "filename_template": "amdgpu-exporter-{tag}~22.04_amd64.deb",
                "targets": ["standalone"],
            },
            "exporter-debian-Ubuntu-24.04": {
                "filename_template": "amdgpu-exporter-{tag}~24.04_amd64.deb",
                "targets": ["standalone"],
            },
            "sriov-exporter-debian-Ubuntu-22.04": {
                "filename_template": "amdgpu-exporter-sriov-{tag}~22.04_amd64.deb",
                "targets": ["hypervisor"],
            },
            "sriov-exporter-debian-Ubuntu-24.04": {
                "filename_template": "amdgpu-exporter-sriov-{tag}~24.04_amd64.deb",
                "targets": ["hypervisor"],
            },
        },
    },
    "dcm": {
        "s3_prefix": "device-config-manager",
        "versioning": "rocm",
        "containers": {
            "config-manager": {
                "targets": ["k8", "openshift"],
            },
        },
    },
    # gpu-operator is ROCm-agnostic: nightly tag format is {version}-{date},
    # no rocm_version component.  versioning="simple" selects this path.
    "gpu-operator": {
        "s3_prefix": "gpu-operator",
        "versioning": "simple",
        "containers": {
            "gpu-controller-manager": {
                "targets": ["k8"],
            },
            "gpu-operator-utils": {
                "targets": ["k8", "openshift"],
            },
            "remediation-config-utils": {
                "targets": ["k8", "openshift"],
            },
        },
        "helm_charts": {
            "gpu-operator": {
                "filename_template": "gpu-operator-helm-k8s-{tag}.tgz",
                "targets": ["k8"],
            },
        },
        "olm_bundles": {
            "gpu-operator": {
                "filename_template": "gpu-operator-olm-bundle-{tag}.tar.gz",
                "targets": ["openshift"],
            },
        },
    },
    "dra": {
        "s3_prefix": "k8s-gpu-dra-driver",
        "versioning": "rocm",
        "containers": {
            "dra-driver-image": {
                "targets": ["k8", "openshift"],
                # created when the baseline has no such entry
                "entry": {
                    "key": "draDriver.image",
                    "location": "container://<registry>/amdpsdo/k8s-gpu-dra-driver",
                    "kind": "container",
                    "secret": PULL_SECRET,
                },
            },
        },
        "helm_charts": {
            "dra-driver": {
                "filename_template": "k8s-gpu-dra-driver-helm-k8s-{tag}.tgz",
                "targets": ["k8"],
            },
        },
    },
}

VALID_TARGETS = ("k8", "openshift", "standalone", "hypervisor")


def die(msg):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------------------
# CloudFront S3 listing helpers
# ---------------------------------------------------------------------------

def _s3_list_prefixes(prefix, retries=3, backoff=5):
    """List subdirectory names under a given S3 prefix via CloudFront XML listing."""
    url = f"{CLOUDFRONT_BASE}/?list-type=2&delimiter=/&prefix={prefix}"
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "gen-image-manifest/2.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310 - HTTPS to CloudFront only
                body = resp.read().decode("utf-8")
            break
        except (urllib.error.HTTPError, urllib.error.URLError, OSError) as exc:
            if attempt < retries - 1:
                wait = backoff * (attempt + 1)
                print(f"  Retry {attempt + 1}/{retries} in {wait}s for {prefix}: {exc}", file=sys.stderr)
                time.sleep(wait)
            else:
                print(f"  WARNING: CloudFront listing failed for {prefix}: {exc}", file=sys.stderr)
                return []

    root = ET.fromstring(body)  # nosec B314 - body from CloudFront (trusted, HTTPS-only)
    ns = ""
    if root.tag.startswith("{"):
        ns = root.tag.split("}")[0] + "}"

    entries = []
    for cp in root.findall(f".//{ns}CommonPrefixes/{ns}Prefix"):
        text = cp.text or ""
        name = text[len(prefix):].strip("/")
        if name:
            entries.append(name)
    return entries


def _resolve_nightly_date(s3_prefix, comp):
    """Auto-detect the latest nightly date folder (YYYYMMDD) from CloudFront.

    Returns the date string. Falls back to today (UTC) if listing fails.
    """
    print(f"  Auto-detecting latest nightly date for {comp}...", file=sys.stderr)
    prefix = f"{s3_prefix}/nightly/"
    entries = _s3_list_prefixes(prefix)
    dates = sorted(e for e in entries if re.match(r"^\d{8}$", e))
    if dates:
        print(f"  {comp}: latest nightly date: {dates[-1]}", file=sys.stderr)
        return dates[-1]
    fallback = datetime.now(timezone.utc).strftime("%Y%m%d")
    print(f"  WARNING: Could not detect latest nightly date for {comp} "
          f"— using today ({fallback})", file=sys.stderr)
    return fallback


def _resolve_prerelease_tag(s3_prefix, version, rocm_version, comp):
    """Auto-detect the latest pre-release tag matching version and rocm_version.

    Folders look like: v1.5.3-10.1.0-1 (GA) or v1.5.3-10.1.0rc2-2 (RC).
    GA takes priority over any RC; within each tier picks the highest build number.
    Dies if no matching folder is found.
    """
    print(f"  Auto-detecting latest pre-release for {comp} "
          f"({version}-{rocm_version}*)...", file=sys.stderr)
    entries = _s3_list_prefixes(f"{s3_prefix}/pre-release/")

    ga_pat = re.compile(rf"^{re.escape(version)}-{re.escape(rocm_version)}-(\d+)$")
    rc_pat = re.compile(rf"^{re.escape(version)}-{re.escape(rocm_version)}rc(\d+)-(\d+)$")

    # GA takes priority over any RC
    ga = [e for e in entries if ga_pat.match(e)]
    if ga:
        tag = max(ga, key=lambda e: int(ga_pat.match(e).group(1)))
        print(f"  Resolved (GA): {tag}", file=sys.stderr)
        return tag

    # No GA — pick highest RC, then highest build
    rc = []
    for e in entries:
        m = rc_pat.match(e)
        if m:
            rc.append((int(m.group(1)), int(m.group(2)), e))

    if rc:
        tag = max(rc)[2]
        print(f"  Resolved (RC): {tag}", file=sys.stderr)
        return tag

    die(f"no pre-release found matching {version}-{rocm_version}* "
        f"under {s3_prefix}/pre-release/")


def load_config(config_path):
    """Load and validate scenario config YAML."""
    path = Path(config_path)
    if not path.exists():
        die(f"scenario config not found: {path}")

    with open(path) as f:
        config = yaml.safe_load(f)

    if not isinstance(config, dict):
        die(f"{path}: config is not a YAML mapping")

    for key in ("baseline", "mode", "target", "overrides"):
        if key not in config:
            die(f"{path}: missing required key '{key}'")

    if config["mode"] not in ("nightly", "pre-release"):
        die(f"{path}: mode must be 'nightly' or 'pre-release', got '{config['mode']}'")

    if config["target"] not in VALID_TARGETS:
        die(f"{path}: target must be one of {VALID_TARGETS}, got '{config['target']}'")

    if not isinstance(config["overrides"], dict):
        die(f"{path}: 'overrides' must be a mapping")

    for comp in config["overrides"]:
        if comp not in COMPONENT_CATALOG:
            die(f"{path}: unknown override component '{comp}'. "
                f"Valid: {list(COMPONENT_CATALOG)}")

    if config["mode"] == "nightly" and "rocm_version" not in config:
        # rocm_version is only required when at least one override component
        # uses the default (rocm) versioning scheme.  Components with
        # versioning="simple" (e.g. gpu-operator) embed only the date.
        needs_rocm = any(
            COMPONENT_CATALOG[comp].get("versioning", "rocm") != "simple"
            for comp in config["overrides"]
        )
        if needs_rocm:
            die(f"{path}: nightly mode requires 'rocm_version' for components "
                f"that use the rocm versioning scheme")

    if config["mode"] == "pre-release":
        for comp, comp_cfg in config["overrides"].items():
            has_tag = "image_tag" in comp_cfg
            has_version = "version" in comp_cfg
            if not has_tag and not has_version:
                die(f"{path}: pre-release override for '{comp}' must have "
                    f"either 'image_tag' (pin) or 'version' (auto-detect)")
            if has_version and not has_tag and "rocm_version" not in config:
                die(f"{path}: pre-release auto-detect for '{comp}' requires "
                    f"'rocm_version' at the top level")

    return config


def load_baseline(config, ci_internal_dir):
    """Load the baseline seed manifest, return a deep copy."""
    baseline_rel = config["baseline"]
    baseline_path = ci_internal_dir / baseline_rel
    if not baseline_path.exists():
        die(f"baseline not found: {baseline_path}")

    with open(baseline_path) as f:
        baseline = yaml.safe_load(f)

    if not isinstance(baseline, dict) or "images" not in baseline:
        die(f"{baseline_path}: baseline must have an 'images' key")

    target = config["target"]
    if target not in baseline["images"]:
        die(f"{baseline_path}: missing target section '{target}'")

    return copy.deepcopy(baseline)


def resolve_tags(config, date_override=None):
    """Resolve image_tag for each override component.

    Returns dict mapping component name to its resolved tag string.

    Nightly: auto-detects latest date per component from CloudFront if no date provided.
    Pre-release: auto-detects latest RC + build from CloudFront if no image_tag provided.
    """
    mode = config["mode"]
    tags = {}
    pinned_date = date_override or config.get("date") if mode == "nightly" else None

    for comp, comp_cfg in config["overrides"].items():
        s3_prefix = COMPONENT_CATALOG[comp]["s3_prefix"]

        if mode == "pre-release":
            if "image_tag" in comp_cfg:
                tags[comp] = comp_cfg["image_tag"]
            else:
                tags[comp] = _resolve_prerelease_tag(
                    s3_prefix, comp_cfg["version"], config["rocm_version"], comp)

        else:  # nightly
            if "version" not in comp_cfg:
                die(f"nightly override for '{comp}' must have 'version'")
            date = pinned_date or _resolve_nightly_date(s3_prefix, comp)
            if COMPONENT_CATALOG[comp].get("versioning") == "simple":
                # e.g. gpu-operator: v1.5.3-20261127 (no rocm_version)
                tags[comp] = f"{comp_cfg['version']}-{date}"
            else:
                tags[comp] = f"{comp_cfg['version']}-{config['rocm_version']}a{date}"

    return tags


def _s3_directory(s3_prefix, mode, tag, date=None):
    """Build the S3 directory path for a component's artifacts."""
    if mode == "nightly":
        if not date:
            # rocm scheme: v1.5.3-10.2.0a20260923 → 20260923
            # simple scheme: v0.0.1-20261127 → 20261127
            date = tag.rsplit("a", 1)[-1] if "a" in tag else tag.rsplit("-", 1)[-1]
        return f"{s3_prefix}/nightly/{date}"
    else:
        return f"{s3_prefix}/pre-release/{tag}"


def download_artifacts(config, tags, download_dir, dry_run=False):
    """Download helm charts and debs from CloudFront for override components.

    Returns dict mapping artifact_key to local filename (basename only).
    """
    target = config["target"]
    mode = config["mode"]
    date = config.get("date")
    downloads = {}
    failures = []

    os.makedirs(download_dir, exist_ok=True)

    for comp, tag in tags.items():
        catalog = COMPONENT_CATALOG[comp]
        s3_prefix = catalog["s3_prefix"]
        s3_dir = _s3_directory(s3_prefix, mode, tag, date)

        for art_key, art_cfg in catalog.get("helm_charts", {}).items():
            if target not in art_cfg["targets"]:
                continue
            filename = art_cfg["filename_template"].format(tag=tag)
            url = f"{CLOUDFRONT_BASE}/{s3_dir}/{filename}"
            local_path = os.path.join(download_dir, filename)
            dk = f"helm:{art_key}"

            if dry_run:
                print(f"  [dry-run] would download: {url}", file=sys.stderr)
                downloads[dk] = filename
                continue

            if not _download_file(url, local_path):
                failures.append(f"{art_key}: {url}")
            else:
                downloads[dk] = filename

        for art_key, art_cfg in catalog.get("debs", {}).items():
            if target not in art_cfg["targets"]:
                continue
            filename = art_cfg["filename_template"].format(tag=tag)
            url = f"{CLOUDFRONT_BASE}/{s3_dir}/{filename}"
            local_path = os.path.join(download_dir, filename)
            dk = f"deb:{art_key}"

            if dry_run:
                print(f"  [dry-run] would download: {url}", file=sys.stderr)
                downloads[dk] = filename
                continue

            if not _download_file(url, local_path):
                failures.append(f"{art_key}: {url}")
            else:
                downloads[dk] = filename

        for art_key, art_cfg in catalog.get("olm_bundles", {}).items():
            if target not in art_cfg["targets"]:
                continue
            filename = art_cfg["filename_template"].format(tag=tag)
            url = f"{CLOUDFRONT_BASE}/{s3_dir}/{filename}"
            local_path = os.path.join(download_dir, filename)
            dk = f"olm:{art_key}"

            if dry_run:
                print(f"  [dry-run] would download: {url}", file=sys.stderr)
                downloads[dk] = filename
                continue

            if not _download_file(url, local_path):
                failures.append(f"{art_key}: {url}")
            else:
                downloads[dk] = filename

    if failures:
        print(f"\nerror: {len(failures)} download(s) failed:", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        die(f"{len(failures)} required artifact(s) failed to download — cannot generate a complete manifest")

    return downloads


def _download_file(url, local_path, retries=3, backoff=5):
    """Download a single file with retry. Returns True on success."""
    print(f"  downloading {os.path.basename(local_path)} ...", file=sys.stderr, end=" ")
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "gen-image-manifest/2.0"})
            with urllib.request.urlopen(req, timeout=60) as resp:  # nosec B310 - HTTPS to CloudFront only
                with open(local_path, "wb") as f:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
            size_kb = os.path.getsize(local_path) / 1024
            print(f"ok ({size_kb:.0f} KB)", file=sys.stderr)
            return True
        except (urllib.error.HTTPError, urllib.error.URLError, OSError) as exc:
            if attempt < retries - 1:
                wait = backoff * (attempt + 1)
                print(f"retry {attempt + 1}/{retries} in {wait}s...", file=sys.stderr, end=" ")
                time.sleep(wait)
            else:
                print(f"FAILED ({exc})", file=sys.stderr)
                return False


def merge_and_write(baseline, config, tags, downloads, output_path, registries=None):
    """Merge override versions into baseline and write the output manifest."""
    target = config["target"]
    target_entries = baseline["images"][target]

    # Apply driver registry from registries.json (run_sanity.sh generates this).
    # For OpenShift the driver location is hardcoded in the baseline to the internal
    # registry and must not be overridden.
    if target != "openshift" and registries and os.path.exists(registries):
        with open(registries) as f:
            reg_info = json.load(f)
        driver_registry = reg_info.get("driver-registry", {}).get("value")
        if driver_registry and "driver" in target_entries:
            if "location" not in target_entries["driver"]:
                target_entries["driver"]["location"] = f"container://{driver_registry}/amdgpu_kmod"
                print(f"  driver registry: {driver_registry}", file=sys.stderr)

    for comp, tag in tags.items():
        catalog = COMPONENT_CATALOG[comp]

        # Set version on container entries
        for container_name, container_cfg in catalog["containers"].items():
            if target not in container_cfg["targets"]:
                continue
            if container_name not in target_entries:
                die(f"baseline is missing expected entry '{container_name}' "
                    f"under images.{target}")
            target_entries[container_name]["version"] = tag

        # Add/update helm chart entries
        for art_key, art_cfg in catalog.get("helm_charts", {}).items():
            if target not in art_cfg["targets"]:
                continue
            filename = downloads.get(f"helm:{art_key}")
            if not filename:
                continue
            target_entries[art_key] = {
                "location": f"file://downloads/{filename}",
                "version": tag,
                "kind": "helm-chart",
            }

        # Add/update deb entries
        for art_key, art_cfg in catalog.get("debs", {}).items():
            if target not in art_cfg["targets"]:
                continue
            filename = downloads.get(f"deb:{art_key}")
            if not filename:
                continue
            target_entries[art_key] = {
                "location": f"file://downloads/{filename}",
                "version": tag,
                "kind": "debian",
            }

        # Add/update OLM bundle entries (OpenShift only).
        # Replaces the baseline olm-subscription entry with a local bundle so
        # nightly builds are installed via a custom CatalogSource rather than
        # the certified-operators channel.
        for art_key, art_cfg in catalog.get("olm_bundles", {}).items():
            if target not in art_cfg["targets"]:
                continue
            filename = downloads.get(f"olm:{art_key}")
            if not filename:
                continue
            target_entries[art_key] = {
                "location": f"file://downloads/{filename}",
                "version": tag,
                "kind": "olm-bundle",
            }

    # Omit container entries that have no location — the baseline may keep unfilled
    # placeholder slots (e.g. driver when no --registries is provided). Every
    # container entry must have a location or manifest validation fails at
    # test-collection time.
    for name, entry in list(target_entries.items()):
        if isinstance(entry, dict) and entry.get("kind") == "container" and not entry.get("location"):
            print(f"  omitting {name}: container entry has no location", file=sys.stderr)
            del target_entries[name]

    # Strip non-target sections — output only meta + the selected target.
    # Wrap entries under the operator-name key so the output matches the nested
    # format expected by manifest_util.py and validate_manifest.py:
    #   images.<target>.<op_name>.<entry_name>
    op_name = baseline["images"]["meta"].get("operator", "gpu-operator")
    manifest = {
        "images": {
            "meta": baseline["images"]["meta"],
            target: {
                op_name: target_entries,
            },
        }
    }

    write_manifest(manifest, output_path)


def write_manifest(manifest, output_path):
    """Write manifest YAML to file or stdout."""
    content = yaml.dump(manifest, default_flow_style=False, sort_keys=False)
    if output_path == "-":
        sys.stdout.write(content)
    else:
        os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
        with open(output_path, "w") as f:
            f.write(content)
        print(f"\nWrote manifest to {output_path}", file=sys.stderr)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Generate pytest image manifest from baseline + scenario config.",
        epilog="Run from the repository root.",
    )
    parser.add_argument(
        "config",
        help="Path to scenario config YAML (e.g. ci-internal/nightly-dme-dcm.yaml)",
    )
    parser.add_argument(
        "--target",
        choices=VALID_TARGETS,
        help="Override deployment target from config (k8, openshift, standalone, hypervisor)",
    )
    parser.add_argument(
        "--date",
        help="Override date for nightly mode (YYYYMMDD, default: today UTC)",
    )
    parser.add_argument(
        "--output", "-o",
        help="Output manifest path (default: tests/pytests/images.yaml)",
    )
    parser.add_argument(
        "--download-dir",
        help="Download directory (default: tests/pytests/downloads/)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print manifest to stdout, skip actual downloads",
    )
    parser.add_argument(
        "--repo-root",
        help="Repository root directory (default: auto-detect from script location)",
    )
    parser.add_argument(
        "--registries",
        default=None,
        help="Path to registries.json (for driver registry location)",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    # Resolve repo root
    if args.repo_root:
        repo_root = Path(args.repo_root).resolve()
    else:
        repo_root = Path(__file__).resolve().parent.parent

    ci_internal_dir = repo_root / "ci-internal"
    default_output = str(repo_root / "tests" / "pytests" / "images.yaml")
    default_download_dir = str(repo_root / "tests" / "pytests" / "downloads")

    output_path = args.output or ("-" if args.dry_run else default_output)
    download_dir = args.download_dir or default_download_dir

    # Load config and baseline
    config = load_config(args.config)
    if args.target:
        config["target"] = args.target
    baseline = load_baseline(config, ci_internal_dir)

    if args.date and config["mode"] != "nightly":
        die("--date is only valid for nightly mode")

    # Apply CLI date override to config so download_artifacts() uses it too
    if args.date:
        config["date"] = args.date

    # Resolve image tags
    tags = resolve_tags(config, date_override=args.date)

    print(f"Mode: {config['mode']}, Target: {config['target']}", file=sys.stderr)
    for comp, tag in tags.items():
        print(f"  {comp}: {tag}", file=sys.stderr)

    # Download artifacts
    downloads = download_artifacts(config, tags, download_dir, dry_run=args.dry_run)

    # Merge and write
    merge_and_write(baseline, config, tags, downloads, output_path, registries=args.registries)


if __name__ == "__main__":
    main()
