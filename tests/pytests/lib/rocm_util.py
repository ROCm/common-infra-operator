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

"""Host ROCm discovery helpers.

Nodes record their ROCm install in /etc/rocm_metadata.conf (written by
ci-internal/ansible/tasks/rocm-metadata.yml or by ROCmTest installs).  When
amd-smi is not on PATH and not under /opt/rocm (e.g. a versioned
/opt/rocm-<ver> install with no /opt/rocm symlink), ROCM_PATH from that file
tells us where it is.
"""

import configparser
import re

ROCM_METADATA_FILE = "/etc/rocm_metadata.conf"

# Conservative path charset: the result is interpolated into shell commands by
# callers, so anything with whitespace or shell metacharacters is rejected.
_SAFE_ABS_PATH = re.compile(r"/[A-Za-z0-9_.+/-]*")


def amd_smi_from_rocm_metadata(conf_text: str) -> str | None:
    """Return '<ROCM_PATH>/bin/amd-smi' from rocm_metadata.conf text, or None
    if the text has no usable ROCM_PATH (absolute, and free of whitespace and
    shell metacharacters)."""
    parser = configparser.ConfigParser()
    try:
        parser.read_string(conf_text)
    except configparser.Error:
        return None
    rocm_path = parser.defaults().get("rocm_path", "").strip().rstrip("/")
    if not rocm_path or not _SAFE_ABS_PATH.fullmatch(rocm_path):
        return None
    return f"{rocm_path}/bin/amd-smi"
