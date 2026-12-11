#!/usr/bin/python3

# (C) 2026 Canonical Ltd.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.

import os
import subprocess
import sys
import unittest
from unittest import mock

# Add parent directory to path to import UbuntuDrivers
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import UbuntuDrivers.detect  # noqa: E402

KERNEL = "7.0.0-44-generic"
MODULE_PATH = f"/lib/modules/{KERNEL}/kernel/nvidia-580/nvidia.ko"


class TestNvidiaModulePath(unittest.TestCase):
    """Test the lookup of the NVIDIA module for the next boot kernel"""

    def resolve(self, **check_output):
        with mock.patch("os.path.exists", return_value=True), mock.patch(
            "subprocess.check_output", **check_output
        ) as run:
            path = UbuntuDrivers.detect._resolve_nvidia_module_path_for_kernel(KERNEL)
        return path, run

    def test_module_path_comes_from_modinfo(self):
        """The path is the file that modinfo resolves for the given kernel.

        A search of the modules directory is not correct: linux-signatures-nvidia
        installs nvidia.ko.sig files for each driver series (LP: #2178470).
        """
        path, run = self.resolve(return_value=MODULE_PATH + "\n")
        self.assertEqual(path, MODULE_PATH)
        self.assertEqual(run.call_args[0][0], ["modinfo", "-k", KERNEL, "-n", "nvidia"])

    def test_module_not_found(self):
        """No path when modinfo does not find the module for the given kernel"""
        path, _ = self.resolve(side_effect=subprocess.CalledProcessError(1, "modinfo"))
        self.assertIsNone(path)

    def test_kernel_not_known(self):
        self.assertIsNone(
            UbuntuDrivers.detect._resolve_nvidia_module_path_for_kernel(None)
        )


if __name__ == "__main__":
    unittest.main()
