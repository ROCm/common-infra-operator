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

Logger = logging.getLogger("lib.amdnic")

NIC_VENDOR_ID = "1dd8"


def _load_nic_features():
    module_dir = os.path.dirname(os.path.abspath(__file__))
    json_file = os.path.join(module_dir, "files", "amdnic-features.json")
    with open(json_file, "r") as fp:
        return json.load(fp)


def get_amdnic_device_series(device_id) -> str:
    data = _load_nic_features()
    dev_id_str = str(device_id).strip()
    if not dev_id_str.lower().startswith("0x"):
        dev_id_str = f"0x{dev_id_str}"
    for entry in data["amd-nic-devs"]:
        if dev_id_str in entry.get("device-id", []):
            return entry.get("series", "UNKNOWN")
    return "UNKNOWN"


def get_amdnic_device_type(device_id) -> str:
    data = _load_nic_features()
    dev_id_str = str(device_id).strip()
    if not dev_id_str.lower().startswith("0x"):
        dev_id_str = f"0x{dev_id_str}"
    for entry in data["amd-nic-devs"]:
        if dev_id_str in entry.get("device-id", []):
            return entry.get("type", "unknown")
    return "unknown"


def get_nic_features(device_id) -> dict:
    data = _load_nic_features()
    dev_id_str = str(device_id).strip()
    if not dev_id_str.lower().startswith("0x"):
        dev_id_str = f"0x{dev_id_str}"
    for entry in data["amd-nic-devs"]:
        if dev_id_str in entry.get("device-id", []):
            return entry.get("features", {})
    return {}
