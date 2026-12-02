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

from enum import Enum


class TestRunnerFramework(str, Enum):
    """Test-runner framework identifier.

    Values are uppercase ("RVS", "AGFHC") — the canonical form used by
    configmap JSON, K8s job specs, and the ANR stack.  Call .lower() where
    lowercase is required (e.g. amdgpu-features.json keys, spec_util options).

    Construction always normalises case:
        TestRunnerFramework.from_string("rvs")   -> TestRunnerFramework.RVS
        TestRunnerFramework.from_string("AGFHC") -> TestRunnerFramework.AGFHC

    Because this class inherits from str, existing comparisons against the
    uppercase string literals ("RVS", "AGFHC") continue to evaluate correctly
    without change.
    """

    RVS   = "RVS"
    AGFHC = "AGFHC"

    def __str__(self) -> str:
        return self.value

    @classmethod
    def from_string(cls, s: str) -> "TestRunnerFramework":
        """Accept any case variant and return the canonical enum member."""
        try:
            return cls(s.upper())
        except ValueError:
            raise ValueError(
                f"Unknown test-runner framework: {s!r}. "
                f"Expected one of: {[m.value for m in cls]}"
            )
