#!/usr/bin/python3

# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.

import io
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

import click.testing

# Add parent directory to path to import the ubuntu-drivers script
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# The script has no .py suffix: compile it into a namespace, as test_welcome_page does
ubuntu_drivers_path = os.path.join(os.path.dirname(__file__), "..", "ubuntu-drivers")
with open(ubuntu_drivers_path, "r") as f:
    ubuntu_drivers_code = f.read()
ubuntu_drivers_ns = {}
exec(compile(ubuntu_drivers_code, ubuntu_drivers_path, "exec"), ubuntu_drivers_ns)

kernel_modules_extra_to_add = ubuntu_drivers_ns["_kernel_modules_extra_to_add"]
greet = ubuntu_drivers_ns["greet"]


class FakePackage:
    def __init__(self, name, installed=False):
        self.name = name
        self.current_ver = "1" if installed else None


class FakeCache:
    """The part of apt_pkg.Cache that _kernel_modules_extra_to_add() uses"""

    def __init__(self, installed=()):
        names = [
            "linux-modules-nvidia-535-6.8.0-1-generic",
            "linux-image-6.8.0-1-generic",
            "linux-modules-extra-6.8.0-1-generic",
            "linux-image-6.8.0-2-generic",
            "linux-modules-extra-6.8.0-2-generic",
            "linux-image-lowlatency",
        ]
        self.packages = [FakePackage(n, n in installed) for n in names]
        self.by_name = {p.name: p for p in self.packages}

    def __getitem__(self, name):
        return self.by_name[name]


class FakeDepCache:
    """Marks a package and the kernel image it depends on, like apt_pkg.DepCache"""

    depends = {
        "linux-modules-nvidia-535-6.8.0-1-generic": "linux-image-6.8.0-1-generic"
    }

    def __init__(self):
        self.marked = set()

    def mark_install(self, pkg):
        self.marked.add(pkg.name)
        if pkg.name in self.depends:
            self.marked.add(self.depends[pkg.name])

    def marked_install(self, pkg):
        return pkg.name in self.marked


class KernelModulesExtraTest(unittest.TestCase):
    """_kernel_modules_extra_to_add() finds the -extra package of a new kernel"""

    def add(self, cache, to_install):
        with patch.object(
            ubuntu_drivers_ns["apt_pkg"], "DepCache", return_value=FakeDepCache()
        ):
            return kernel_modules_extra_to_add(cache, to_install)

    def test_new_kernel_gets_its_modules_extra(self):
        cache = FakeCache()
        driver = ["linux-modules-nvidia-535-6.8.0-1-generic"]
        # only the kernel the driver depends on: not 6.8.0-2, not the metapackage
        self.assertEqual(
            self.add(cache, driver), ["linux-modules-extra-6.8.0-1-generic"]
        )

    def test_installed_modules_extra_is_not_added_again(self):
        cache = FakeCache(installed=["linux-modules-extra-6.8.0-1-generic"])
        driver = ["linux-modules-nvidia-535-6.8.0-1-generic"]
        self.assertEqual(self.add(cache, driver), [])

    def test_queued_modules_extra_is_not_added_again(self):
        cache = FakeCache()
        queued = [
            "linux-modules-nvidia-535-6.8.0-1-generic",
            "linux-modules-extra-6.8.0-1-generic",
        ]
        self.assertEqual(self.add(cache, queued), [])

    def test_unknown_package_is_skipped(self):
        self.assertEqual(self.add(FakeCache(), ["not-in-the-cache"]), [])

    def test_an_error_does_not_block_the_install(self):
        stderr = io.StringIO()
        with patch.object(
            ubuntu_drivers_ns["apt_pkg"], "DepCache", side_effect=RuntimeError("boom")
        ), patch("sys.stderr", stderr):
            self.assertEqual(kernel_modules_extra_to_add(FakeCache(), []), [])
        self.assertIn("could not compute kernel modules-extra", stderr.getvalue())


class InstallExitCodeTest(unittest.TestCase):
    """ubuntu-drivers install exits with the status of the apt transaction"""

    def run_install(self, status, args=()):
        fake = {
            "command_install": MagicMock(return_value=status),
            "install_gpgpu": MagicMock(return_value=status),
            "is_lxc_container": MagicMock(return_value=False),
        }
        with patch("os.geteuid", return_value=0), patch.dict(ubuntu_drivers_ns, fake):
            return click.testing.CliRunner().invoke(greet, ["install", *args])

    def test_failed_apt_exit_code_is_passed_on(self):
        self.assertEqual(self.run_install(100).exit_code, 100)

    def test_failed_gpgpu_install_exit_code_is_passed_on(self):
        self.assertEqual(self.run_install(100, ["--gpgpu"]).exit_code, 100)

    def test_success_exits_with_zero(self):
        # command_install() returns None when nothing has to be installed
        self.assertEqual(self.run_install(None).exit_code, 0)
        self.assertEqual(self.run_install(0).exit_code, 0)


if __name__ == "__main__":
    unittest.main()
