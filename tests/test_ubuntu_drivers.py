#!/usr/bin/python3

# (C) 2012 Canonical Ltd.
# Author: Martin Pitt <martin.pitt@ubuntu.com>
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.

import os
import unittest
import subprocess
import resource
import sys
import tempfile
import shutil
import logging

# from gi.repository import GLib
from gi.repository import UMockdev
from unittest.mock import patch
import apt_pkg
import aptdaemon.test

import UbuntuDrivers.detect
import UbuntuDrivers.kerneldetection

import testarchive

TEST_DIR = os.path.abspath(os.path.dirname(__file__))
ROOT_DIR = os.path.dirname(TEST_DIR)

# show aptdaemon log in test output?
APTDAEMON_LOG = False
# show aptdaemon debug level messages?
APTDAEMON_DEBUG = False

dbus_address = None


# modalias of an nvidia card covered by our nvidia-* packages
modalias_nv = "pci:v000010DEd000010C3sv00003842sd00002670bc03sc03i00"
modalias_nv_2 = "pci:v000010DEd00002777sv00003842sd00002670bc03sc03i00"


def gen_fakehw():
    """Generate an UMockdev.Testbed object for testing"""

    t = UMockdev.Testbed.new()
    # covered by vanilla.deb
    t.add_device(
        "pci",
        "white",
        None,
        ["modalias", "pci:v00001234d00sv00000001sd00bc00sc00i00"],
        [],
    )
    # covered by chocolate.deb
    t.add_device(
        "usb", "black", None, ["modalias", "usb:v9876dABCDsv01sd02bc00sc01i05"], []
    )
    # covered by nvidia-*.deb
    t.add_device("pci", "graphics", None, ["modalias", modalias_nv], [])
    t.add_device("pci", "graphics_2", None, ["modalias", modalias_nv_2], [])
    # not covered by any driver package
    t.add_device("pci", "grey", None, ["modalias", "pci:vDEADBEEFd00"], [])
    t.add_device("ssb", "yellow", None, [], ["MODALIAS", "pci:vDEADBEEFd00"])
    # covered by stracciatella.deb / universe
    t.add_device(
        "pci",
        "orange",
        None,
        ["modalias", "pci:v98761234d00sv00000001sd00bc00sc00i00"],
        [],
    )
    # covered by neapolitan.deb / restricted
    t.add_device(
        "pci",
        "purple",
        None,
        ["modalias", "pci:v67891234d00sv00000001sd00bc00sc00i00"],
        [],
    )
    # covered by tuttifrutti.deb / multiverse
    t.add_device(
        "usb", "aubergine", None, ["modalias", "usb:v1234dABCDsv01sd02bc00sc01i05"], []
    )
    # covered by oem-pistacchio-meta.deb
    t.add_device("dmi", "pistacchio", None, ["modalias", "dmi:aaapnXPS137390:a"], [])

    return t


def gen_fakearchive():
    """Generate a fake archive for testing"""

    a = testarchive.Archive()
    a.create_deb(
        "vanilla",
        component="main",
        extra_tags={
            "Modaliases": "vanilla(pci:v00001234d*sv*sd*bc*sc*i*, pci:v0000BEEFd*sv*sd*bc*sc*i*)",
            "Origin": "",
            "Component": "main",
        },
    )
    a.create_deb(
        "chocolate",
        dependencies={"Depends": "xserver-xorg-core"},
        extra_tags={
            "Modaliases": "chocolate(usb:v9876dABCDsv*sd*bc00sc*i*, pci:v0000BEEFd*sv*sd*bc*sc*i00)"
        },
    )

    # packages for testing X.org driver ABI installability
    a.create_deb(
        "xserver-xorg-core",
        version="99:1",  # higher than system installed one
        dependencies={"Provides": "xorg-video-abi-4"},
    )
    a.create_deb(
        "nvidia-driver-xxx",
        dependencies={"Depends": "xorg-video-abi-4"},
        extra_tags={
            "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*, pci:v000010DEd000010C4sv*sd*bc03sc*i*,)"
        },
    )

    # Free package in universe
    a.create_deb(
        "stracciatella",
        component="universe",
        extra_tags={
            "Modaliases": "stracciatella(pci:v98761234d*sv*sd*bc*sc*i*, pci:v0000BEEFd*sv*sd*bc*sc*i*)",
            "Component": "universe",
        },
    )

    # Non-free packages
    a.create_deb(
        "neapolitan",
        component="restricted",
        extra_tags={
            "Modaliases": "neapolitan(pci:v67891234d*sv*sd*bc*sc*i*, pci:v0000BEEFd*sv*sd*bc*sc*i*)",
            "Component": "restricted",
        },
    )

    a.create_deb(
        "tuttifrutti",
        component="multiverse",
        extra_tags={
            "Modaliases": "tuttifrutti(usb:v1234dABCDsv*sd*bc00sc*i*, pci:v0000BEEFd*sv*sd*bc*sc*i00)",
            "Component": "multiverse",
        },
    )

    # packages not covered by modalises, for testing detection plugins
    a.create_deb("special", component="universe", extra_tags={"Component": "universe"})
    a.create_deb("picky", component="universe", extra_tags={"Component": "universe"})
    a.create_deb("special-uninst", dependencies={"Depends": "xorg-video-abi-3"})

    return a


def get_deb_arch():
    proc = subprocess.Popen(
        ["dpkg", "--print-architecture"],
        stdout=subprocess.PIPE,
        universal_newlines=True,
    )
    try:
        output = proc.communicate()[0]
        output = output.strip()
    except Exception:
        return None
    return output


class DetectTest(unittest.TestCase):
    """Test UbuntuDrivers.detect"""

    def setUp(self):
        """Create a fake sysfs"""

        self.umockdev = gen_fakehw()

        # no custom detection plugins by default
        self.plugin_dir = tempfile.mkdtemp()
        os.environ["UBUNTU_DRIVERS_DETECT_DIR"] = self.plugin_dir
        os.environ["UBUNTU_DRIVERS_SYS_DIR"] = self.umockdev.get_sys_dir()

    def tearDown(self):
        shutil.rmtree(self.plugin_dir)

    def test_path_get_custom_supported_gpus_priority(self):
        """path_get_custom_supported_gpus() prefers /etc over oem-*-meta"""
        etc_path = "/etc/custom_supported_gpus.json"
        oem_a = "/usr/share/oem-a-meta/custom_supported_gpus.json"
        oem_b = "/usr/share/oem-b-meta/custom_supported_gpus.json"

        # /etc wins even when an oem-*-meta file is also present
        with patch(
            "os.path.exists", side_effect=lambda p: p in (etc_path, oem_a)
        ), patch("glob.glob", return_value=[oem_a]):
            self.assertEqual(
                UbuntuDrivers.detect.path_get_custom_supported_gpus(), etc_path
            )

        # fall back to an oem-*-meta file when /etc does not exist
        with patch(
            "os.path.exists", side_effect=lambda p: p.startswith("/usr/share/oem-")
        ), patch("glob.glob", return_value=[oem_b, oem_a]):
            self.assertEqual(
                UbuntuDrivers.detect.path_get_custom_supported_gpus(), oem_a
            )

        # default to the /etc path when nothing exists
        with patch("os.path.exists", return_value=False), patch(
            "glob.glob", return_value=[]
        ):
            self.assertEqual(
                UbuntuDrivers.detect.path_get_custom_supported_gpus(), etc_path
            )

    @patch("UbuntuDrivers.detect.path_get_custom_supported_gpus")
    def test_is_nv_allowing_runtimepm_supported(self, mocked_pgcsg):
        """_is_nv_allowing_runtimepm_supported() handles -open branches"""
        csg = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        csg.write(
            """{
  "chips": [
    {
      "devid": "0x2D98",
      "name": "GN22-X2",
      "branch": "570-open",
      "features": ["kernelopen", "runtimepm"]
    },
    {
      "devid": "0x2C38",
      "name": "RTX PRO 5000",
      "branch": "580-open",
      "features": ["runtimepm"]
    },
    {
      "devid": "0x2D2C",
      "name": "WN22 ES",
      "branch": "580-open",
      "features": ["kernelopen"]
    }
  ]
}"""
        )
        csg.close()
        self.addCleanup(os.unlink, csg.name)
        mocked_pgcsg.return_value = csg.name

        def alias(did):
            return "pci:v000010DEd0000%ssv00001028sd00000C03bc03sc00i00" % did

        detect = UbuntuDrivers.detect
        # -open branch matches the numeric candidate series
        self.assertTrue(
            detect._is_nv_allowing_runtimepm_supported(alias("2D98"), "570")
        )
        self.assertTrue(
            detect._is_nv_allowing_runtimepm_supported(alias("2C38"), "580")
        )
        # wrong series must not match
        self.assertFalse(
            detect._is_nv_allowing_runtimepm_supported(alias("2D98"), "580")
        )
        # a partial numeric string must not substring-match "580-open"
        self.assertFalse(
            detect._is_nv_allowing_runtimepm_supported(alias("2C38"), "58")
        )
        # device without the runtimepm feature is not supported
        self.assertFalse(
            detect._is_nv_allowing_runtimepm_supported(alias("2D2C"), "580")
        )
        # unknown device is not supported
        self.assertFalse(
            detect._is_nv_allowing_runtimepm_supported(alias("FFFF"), "580")
        )

    @unittest.skipUnless(os.path.isdir("/sys/devices"), "no /sys dir on this system")
    def test_system_modaliases_system(self):
        """system_modaliases() for current system"""
        # Let's skip the test on s390x
        if "s390x" in os.uname().machine:
            self.assertTrue(True)
        else:
            del self.umockdev
            res = UbuntuDrivers.detect.system_modaliases()
            self.assertGreater(len(res), 3)
            self.assertTrue(":" in list(res)[0])

    @patch("UbuntuDrivers.detect._dmidecode_processor_modaliases", return_value={})
    def test_system_modaliases_fake(self, mock_proc):
        """system_modaliases() for fake sysfs"""

        res = UbuntuDrivers.detect.system_modaliases(self.umockdev.get_sys_dir())
        self.assertEqual(
            set(res),
            set(
                [
                    "pci:v00001234d00sv00000001sd00bc00sc00i00",
                    "pci:vDEADBEEFd00",
                    "usb:v9876dABCDsv01sd02bc00sc01i05",
                    "usb:v1234dABCDsv01sd02bc00sc01i05",
                    "pci:v98761234d00sv00000001sd00bc00sc00i00",
                    "pci:v67891234d00sv00000001sd00bc00sc00i00",
                    "dmi:aaapnXPS137390:a",
                    modalias_nv,
                    modalias_nv_2,
                ]
            ),
        )
        self.assertTrue(res["pci:vDEADBEEFd00"].endswith("/sys/devices/grey"))

    def test_system_midrs_fake(self):
        """system_midrs() returns all unique CPU types"""

        sys_dir = self.umockdev.get_sys_dir()
        midr_values = [
            "0x00000000410fd4f0",
            "0x00000000410fd4f0",
            "0x00000000410fd050",
            "0x000000004e0f0100",
        ]
        for cpu, midr in enumerate(midr_values):
            identification_dir = os.path.join(
                sys_dir,
                "devices",
                "system",
                "cpu",
                "cpu%i" % cpu,
                "regs",
                "identification",
            )
            os.makedirs(identification_dir)
            with open(os.path.join(identification_dir, "midr_el1"), "w") as midr_file:
                midr_file.write(midr + "\n")

        res = UbuntuDrivers.detect.system_midrs(sys_dir)

        self.assertEqual(set(res), set(midr_values))
        self.assertTrue(res["0x00000000410fd4f0"].endswith("/identification"))

    def test_system_midrs_missing(self):
        """system_midrs() ignores systems without MIDR files"""

        self.assertEqual(
            UbuntuDrivers.detect.system_midrs(self.umockdev.get_sys_dir()), {}
        )

    def test_parse_midr(self):
        """parse_midr() decodes each MIDR_EL1 field"""

        self.assertEqual(
            UbuntuDrivers.detect.parse_midr("0x0000000041a1d053"),
            UbuntuDrivers.detect.SystemMidr(
                implementer=0x41,
                variant=0xA,
                architecture=0x1,
                part_number=0xD05,
                revision=0x3,
            ),
        )
        self.assertEqual(
            UbuntuDrivers.detect.parse_midr("0x000000004e0f0100"),
            UbuntuDrivers.detect.SystemMidr(
                implementer=0x4E,
                variant=0x0,
                architecture=0xF,
                part_number=0x010,
                revision=0x0,
            ),
        )
        self.assertIsNone(UbuntuDrivers.detect.parse_midr("0x410fd0*"))
        self.assertIsNone(UbuntuDrivers.detect.parse_midr("410fd4f0"))
        self.assertIsNone(UbuntuDrivers.detect.parse_midr("not-a-midr"))

    def test_parse_midr_fields(self):
        """parse_midr_fields() accepts valid MIDR field constraints"""

        expected = frozenset(
            (
                ("implementer", 0x4E),
                ("variant", 0x0),
                ("architecture", 0xF),
                ("part_number", 0x010),
                ("revision", 0x0),
            )
        )
        self.assertEqual(
            UbuntuDrivers.detect.parse_midr_fields(
                "implementer:0x4e,variant:0x0,architecture:0xf,"
                "part_number:0x010,revision:0x0"
            ),
            expected,
        )
        self.assertEqual(
            UbuntuDrivers.detect.parse_midr_fields(
                "revision:0x0,part_number:0x010,architecture:0xf,"
                "variant:0x0,implementer:0x4e"
            ),
            expected,
        )
        self.assertEqual(
            UbuntuDrivers.detect.parse_midr_fields(
                "revision:0x0,part_number:0x10,architecture:0xf,"
                "variant:0x0,implementer:0x4e"
            ),
            expected,
        )
        self.assertIsNone(UbuntuDrivers.detect.parse_midr_fields("unknown:0x1"))
        self.assertIsNone(UbuntuDrivers.detect.parse_midr_fields("implementer:4e"))
        self.assertIsNone(
            UbuntuDrivers.detect.parse_midr_fields("implementer:0x4e,implementer:0x41")
        )
        self.assertIsNone(UbuntuDrivers.detect.parse_midr_fields("part_number:0x1000"))

    def test_system_driver_packages_performance(self):
        """system_driver_packages() performance for a lot of modaliases"""

        # add lots of fake devices/modalises
        for i in range(30):
            self.umockdev.add_device(
                "pci", "pcidev%i" % i, None, ["modalias", "pci:s%04X" % i], []
            )
            self.umockdev.add_device(
                "usb", "usbdev%i" % i, None, ["modalias", "usb:s%04X" % i], []
            )

        start = resource.getrusage(resource.RUSAGE_SELF)
        UbuntuDrivers.detect.system_driver_packages(
            sys_path=self.umockdev.get_sys_dir()
        )
        stop = resource.getrusage(resource.RUSAGE_SELF)

        sec = (stop.ru_utime + stop.ru_stime) - (start.ru_utime + start.ru_stime)
        sys.stderr.write("[%.2f s] " % sec)

        target = 90.0

        self.assertLess(sec, target)

    def test_system_driver_packages_chroot(self):
        """system_driver_packages() for test package repository"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            archive.create_deb(
                "nvidia-driver-440",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            archive.create_deb(
                "nvidia-driver-450",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            archive.create_deb(
                "nvidia-driver-390",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-340",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            archive.create_deb(
                "midr-sherbet-1",
                extra_tags={
                    "Midr": "implementer:0x41,part_number:0xd05",
                    "Modaliases": "meta(pci:v00001234d00sv00000001sd00bc00sc00i00)",
                },
            )
            archive.create_deb(
                "midr-sherbet-2",
                extra_tags={"Midr": "implementer:0x41,part_number:0xd4f"},
            )
            archive.create_deb(
                "midr-wasabi",
                extra_tags={"Midr": "implementer:0x4e,part_number:0x010"},
            )
            chroot.add_repository(archive.path, True, False)

            sys_dir = self.umockdev.get_sys_dir()
            for cpu, midr in enumerate(
                (
                    "0x00000000410fd4f0",
                    "0x00000000410fd050",
                    "0x00000000410fd4f0",
                    "0x000000004e0f0100",
                )
            ):
                identification_dir = os.path.join(
                    sys_dir,
                    "devices",
                    "system",
                    "cpu",
                    "cpu%i" % cpu,
                    "regs",
                    "identification",
                )
                os.makedirs(identification_dir)
                with open(
                    os.path.join(identification_dir, "midr_el1"), "w"
                ) as midr_file:
                    midr_file.write(midr + "\n")

            # # Overwrite sources list generate by aptdaemon testsuite to add
            # # options to apt and ignore unsigned repository
            # sources_list = os.path.join(chroot.path, 'etc/apt/sources.list')
            # with open(sources_list, 'w') as f:
            #     f.write(archive.apt_source)

            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)

            res = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            with patch("UbuntuDrivers.detect._is_manual_install", return_value=False):
                devices = UbuntuDrivers.detect.system_device_drivers(
                    cache, sys_path=sys_dir
                )
        finally:
            chroot.remove()
        self.assertEqual(
            set(res),
            set(
                [
                    "chocolate",
                    "vanilla",
                    "nvidia-driver-xxx",
                    "nvidia-driver-450",
                    "nvidia-driver-390",
                    "nvidia-driver-440",
                    "nvidia-340",
                    "neapolitan",
                    "tuttifrutti",
                    "stracciatella",
                    "midr-sherbet-1",
                    "midr-sherbet-2",
                    "midr-wasabi",
                ]
            ),
        )

        self.assertEqual(
            res["vanilla"]["modalias"], "pci:v00001234d00sv00000001sd00bc00sc00i00"
        )
        self.assertTrue(res["vanilla"]["syspath"].endswith("/devices/white"))
        self.assertFalse(res["vanilla"]["from_distro"])
        self.assertTrue(res["vanilla"]["free"])
        self.assertFalse("vendor" in res["vanilla"])
        self.assertFalse("model" in res["vanilla"])
        self.assertFalse("recommended" in res["vanilla"])

        self.assertTrue(res["chocolate"]["syspath"].endswith("/devices/black"))
        self.assertFalse("vendor" in res["chocolate"])
        self.assertFalse("model" in res["chocolate"])
        self.assertFalse("recommended" in res["chocolate"])

        self.assertEqual(res["nvidia-driver-450"]["modalias"], modalias_nv)
        self.assertTrue(
            "nvidia" in res["nvidia-driver-450"]["vendor"].lower(),
            res["nvidia-driver-450"]["vendor"],
        )
        self.assertTrue(
            "GeForce" in res["nvidia-driver-450"]["model"],
            res["nvidia-driver-450"]["model"],
        )
        self.assertEqual(res["nvidia-driver-450"]["recommended"], True)

        self.assertEqual(res["nvidia-driver-390"]["modalias"], modalias_nv)
        self.assertTrue(
            "nvidia" in res["nvidia-driver-390"]["vendor"].lower(),
            res["nvidia-driver-390"]["vendor"],
        )
        self.assertTrue(
            "GeForce" in res["nvidia-driver-390"]["model"],
            res["nvidia-driver-390"]["model"],
        )
        self.assertEqual(res["nvidia-driver-390"]["recommended"], False)

        self.assertEqual(res["nvidia-driver-440"]["modalias"], modalias_nv)
        self.assertEqual(res["nvidia-driver-440"]["recommended"], False)

        self.assertEqual(res["nvidia-340"]["modalias"], modalias_nv)
        self.assertEqual(res["nvidia-340"]["recommended"], False)

        self.assertFalse(res["neapolitan"]["free"])
        self.assertEqual(res["midr-sherbet-1"]["midr"], "0x00000000410fd050")
        self.assertEqual(res["midr-sherbet-1"]["modalias"], res["vanilla"]["modalias"])
        self.assertEqual(res["midr-sherbet-1"]["syspath"], res["vanilla"]["syspath"])
        self.assertEqual(
            res["midr-sherbet-1"]["midr_syspath"],
            os.path.join(sys_dir, "devices/system/cpu/cpu1/regs/identification"),
        )
        self.assertEqual(res["midr-sherbet-2"]["midr"], "0x00000000410fd4f0")
        self.assertEqual(res["midr-wasabi"]["midr"], "0x000000004e0f0100")
        self.assertNotIn("syspath", res["midr-wasabi"])
        self.assertIn("midr-sherbet-1", devices[res["vanilla"]["syspath"]]["drivers"])
        self.assertIn(
            "midr-wasabi", devices[res["midr-wasabi"]["midr_syspath"]]["drivers"]
        )

    def test_system_driver_packages_chroot_support_branch(self):
        """system_driver_packages() LTSB vs NFB"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-390",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # -updates driver which also should not be recommended
            archive.create_deb(
                "nvidia-driver-440",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            archive.create_deb(
                "nvidia-driver-440-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )

            archive.create_deb(
                "nvidia-driver-418-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-450-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-450",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-455",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )

            archive.create_deb(
                "nvidia-driver-435",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-340",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-440",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-440-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-450-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-418",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-435",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-440",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-450",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-455",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-440-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-450-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-418",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-435",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-440-generic",
                dependencies={"Depends": "linux-modules-nvidia-440-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-450-generic",
                dependencies={"Depends": "linux-modules-nvidia-450-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-450-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-455-generic",
                dependencies={"Depends": "linux-modules-nvidia-455-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-455-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-440-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-450-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-450-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-450-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-generic",
                dependencies={"Depends": "linux-modules-nvidia-435-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-440-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-440-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-450-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-450-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-455-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-455-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-440-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-450-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-450-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-435-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            linux_package = UbuntuDrivers.detect.get_linux(cache)
            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-driver-450"
            )
        finally:
            chroot.remove()

        self.assertTrue("nvidia-driver-450" in res)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(cache, True, res, "nvidia")
        # LTSB always wins on the server
        self.assertEqual(
            set(packages), set(["linux-modules-nvidia-450-generic-hwe-20.04"])
        )
        self.assertEqual(linux_package, "linux-generic-hwe-20.04")
        # Get the linux-modules-nvidia module for the kernel
        # So we expect the DKMS package as a fallback
        self.assertEqual(modules_package, "linux-modules-nvidia-450-generic-hwe-20.04")

    def test_system_driver_packages_chroot_support_branch_pb(self):
        """system_driver_packages() LTSB vs PB"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-390",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # -updates driver which also should not be recommended

            archive.create_deb(
                "nvidia-driver-418-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-450-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-470",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-510",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-headless-no-dkms-450-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-470",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-510",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-450-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-470",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-510",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-450-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-450-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-450-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-470-generic",
                dependencies={"Depends": "linux-modules-nvidia-470-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-470-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-510-generic",
                dependencies={"Depends": "linux-modules-nvidia-510-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-510-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-450-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-450-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-470-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-470-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-510-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-510-5.4.0-25-generic"},
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            linux_package = UbuntuDrivers.detect.get_linux(cache)
            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-driver-510"
            )
        finally:
            chroot.remove()
        self.assertTrue("nvidia-driver-510" in res)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(cache, True, res, "nvidia")
        # LTSB always wins on the server
        self.assertEqual(
            set(packages), set(["linux-modules-nvidia-510-generic-hwe-20.04"])
        )
        self.assertEqual(linux_package, "linux-generic-hwe-20.04")
        # Get the linux-modules-nvidia module for the kernel
        # So we expect the DKMS package as a fallback
        self.assertEqual(modules_package, "linux-modules-nvidia-510-generic-hwe-20.04")

    def test_system_driver_packages_chroot_support_branch_pb_1(self):
        """system_driver_packages() newer LTSB vs older PB"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-390",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # -updates driver which also should not be recommended

            archive.create_deb(
                "nvidia-driver-418-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-450-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-470",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-510",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-520",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-headless-no-dkms-450-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-470",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-510",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-520",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-450-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-470",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-510",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-520",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-450-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-450-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-450-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-470-generic",
                dependencies={"Depends": "linux-modules-nvidia-470-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-470-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-510-generic",
                dependencies={"Depends": "linux-modules-nvidia-510-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-510-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-520-generic",
                dependencies={"Depends": "linux-modules-nvidia-520-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-520-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-450-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-450-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-470-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-470-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-510-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-510-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-520-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-520-5.4.0-25-generic"},
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            linux_package = UbuntuDrivers.detect.get_linux(cache)
            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-driver-520"
            )
        finally:
            chroot.remove()

        self.assertTrue("nvidia-driver-520" in res)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(cache, True, res, "nvidia")
        # LTSB always wins on the server
        self.assertEqual(
            set(packages), set(["linux-modules-nvidia-520-generic-hwe-20.04"])
        )
        self.assertEqual(linux_package, "linux-generic-hwe-20.04")
        # Get the linux-modules-nvidia module for the kernel
        # So we expect the DKMS package as a fallback
        self.assertEqual(modules_package, "linux-modules-nvidia-520-generic-hwe-20.04")

    @patch("UbuntuDrivers.detect.path_get_custom_supported_gpus")
    def test_system_driver_packages_force_install_nvidia(self, mocked_pgcsg):
        """system_driver_packages() force install config points to an older version."""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-390",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000025BAsv*sd*bc03sc*i*)"},
            )
            # -updates driver which also should not be recommended

            archive.create_deb(
                "nvidia-driver-418-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000025BAsv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-450-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000025BAsv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-470",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-510",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000025BAsv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-520",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000025BAsv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            # A package that is not an nvidia-driver-* alternative but matches
            # the same modalias as the pinned device (0x10C3). It must still be
            # listed even when a custom pin collapses the nvidia driver
            # alternatives to the recommended series.
            archive.create_deb(
                "other-10c3-driver",
                extra_tags={
                    "Modaliases": "other(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"
                },
            )

            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-headless-no-dkms-450-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-470",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-510",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-520",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-450-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-470",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-510",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-520",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-450-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-450-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-450-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-470-generic",
                dependencies={"Depends": "linux-modules-nvidia-470-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-470-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-510-generic",
                dependencies={"Depends": "linux-modules-nvidia-510-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-510-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-520-generic",
                dependencies={"Depends": "linux-modules-nvidia-520-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-520-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-450-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-450-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-470-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-470-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-510-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-510-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-520-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-520-5.4.0-25-generic"},
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            # Generate /etc/custom_supported_gpus.json
            csg_file = os.path.abspath(
                os.path.join(chroot.path, "etc", "custom_supported_gpus.json")
            )
            mocked_pgcsg.return_value = csg_file

            # Force install a nvidia driver, normal case
            with open(csg_file, "w") as csg:
                csg.write(
                    """{
 "chips": [
   {
     "devid": "0x10C3",
     "name": "TEST 10C3",
     "branch": "510",
     "features": [
       "runtimepm"
     ]
   },
   {
     "devid": "0x25BA",
     "name": "TEST 25BA",
     "branch": "580.1234",
     "features": [
       "runtimepm"
     ]
   }
 ]
}"""
                )
            res_install_510 = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )

            # Extra a
            with open(csg_file, "w") as csg:
                csg.write(
                    """{
 "chips": [
   {
     "devida": "0x10C3", # tried 'devida' an extra 'a'
     "name": "TEST 10C3",
     "branch": "510",
     "features": [
       "runtimepm"
     ]
   },
   {
     "devid": "0x25BA",
     "name": "TEST 25BA",
     "branch": "580.1234",
     "features": [
       "runtimepm"
     ]
   }
 ]
}"""
                )
            res_wrong_json = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )

            # point to the older version than candidate.
            with open(csg_file, "w") as csg:
                csg.write(
                    """{
 "chips": [
   {
     "devid": "0x10C3",
     "name": "TEST 10C3",
     "branch": "390",
     "features": [
       "runtimepm"
     ]
   },
   {
     "devid": "0x25BA",
     "name": "TEST 25BA",
     "branch": "580.1234",
     "features": [
       "runtimepm"
     ]
   }
 ]
}"""
                )
            res_390_no_470 = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )

            # system_driver_packages() always lists every applicable driver;
            # the custom pinned series is flagged (recommended +
            # is_custom_pinned_driver) but the alternatives are not pruned here.
            res_390_all = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )

            # "ubuntu-drivers install" (auto) selects the custom pinned series.
            install_390 = UbuntuDrivers.detect.get_desktop_package_list(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            # An explicit driver request is honored over the custom pin.
            install_470_explicit = UbuntuDrivers.detect.get_desktop_package_list(
                cache,
                sys_path=self.umockdev.get_sys_dir(),
                driver_string="nvidia-driver-470",
            )

            # point to the same version as candidate.
            with open(csg_file, "w") as csg:
                csg.write(
                    """{
 "chips": [
   {
     "devid": "0x10C3",
     "name": "TEST 10C3",
     "branch": "470",
     "features": [
       "runtimepm"
     ]
   },
   {
     "devid": "0x25BA",
     "name": "TEST 25BA",
     "branch": "580.1234",
     "features": [
       "runtimepm"
     ]
   }
 ]
}"""
                )
            res_same_470 = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )

            # point to a non-exist version of ubuntu-archive (source list).
            with open(csg_file, "w") as csg:
                csg.write(
                    """{
 "chips": [
   {
     "devid": "0x10C3",
     "name": "TEST 10C3",
     "branch": "490.1234",
     "features": [
       "runtimepm"
     ]
   },
   {
     "devid": "0x25BA",
     "name": "TEST 25BA",
     "branch": "580.1234",
     "features": [
       "runtimepm"
     ]
   }
 ]
}"""
                )
            res_470_no_490 = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )

            # point to a specific version from ubuntu-archive (source list) which ID
            # doesn't exist in any other old version
            with open(csg_file, "w") as csg:
                csg.write(
                    """{
 "chips": [
   {
     "devid": "0x2777",
     "name": "TEST 2777",
     "branch": "520",
     "features": [
       "runtimepm"
     ]
   }
 ]
}"""
                )
            res_520_only = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
        finally:
            chroot.remove()

        self.assertTrue("nvidia-driver-510" in res_install_510)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(
            cache, True, res_install_510, "nvidia"
        )
        self.assertEqual(
            set(packages), set(["linux-modules-nvidia-510-generic-hwe-20.04"])
        )

        self.assertTrue("nvidia-driver-470" in res_wrong_json)
        self.assertFalse("nvidia-driver-510" in res_wrong_json)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(
            cache, True, res_wrong_json, "nvidia"
        )
        self.assertEqual(
            set(packages), set(["linux-modules-nvidia-470-generic-hwe-20.04"])
        )

        self.assertTrue("nvidia-driver-470" in res_390_no_470)
        self.assertTrue("nvidia-driver-390" in res_390_no_470)
        # Plain "list" still shows all drivers but prioritizes the custom
        # configuration as the recommended one.
        self.assertTrue(res_390_no_470["nvidia-driver-390"]["recommended"])
        self.assertFalse(res_390_no_470["nvidia-driver-470"]["recommended"])
        packages = UbuntuDrivers.detect.gpgpu_install_filter(
            cache, True, res_390_no_470, "nvidia"
        )
        self.assertEqual(
            set(packages), set(["linux-modules-nvidia-390-generic-hwe-20.04"])
        )

        # system_driver_packages() lists all drivers; the pinned series is
        # flagged recommended + is_custom_pinned_driver, the alternatives are
        # kept (pruning is deferred to auto_install_filter), and other packages
        # matching the same modalias are still listed.
        self.assertTrue("nvidia-driver-390" in res_390_all)
        self.assertTrue("nvidia-driver-470" in res_390_all)
        self.assertTrue(res_390_all["nvidia-driver-390"]["recommended"])
        self.assertFalse(res_390_all["nvidia-driver-470"]["recommended"])
        self.assertTrue(
            res_390_all["nvidia-driver-390"].get("is_custom_pinned_driver", False)
        )
        self.assertFalse(
            res_390_all["nvidia-driver-470"].get("is_custom_pinned_driver", False)
        )
        self.assertTrue("other-10c3-driver" in res_390_all)
        self.assertFalse(
            res_390_all["other-10c3-driver"].get("is_custom_pinned_driver", False)
        )

        # ubuntu-drivers install auto-selects the custom pinned series, but an
        # explicitly requested driver takes precedence over the custom pin.
        self.assertTrue("nvidia-driver-390" in install_390)
        self.assertFalse("nvidia-driver-470" in install_390)
        self.assertTrue("nvidia-driver-470" in install_470_explicit)
        self.assertFalse("nvidia-driver-390" in install_470_explicit)

        self.assertTrue("nvidia-driver-470" in res_same_470)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(
            cache, True, res_same_470, "nvidia"
        )
        self.assertEqual(
            set(packages), set(["linux-modules-nvidia-470-generic-hwe-20.04"])
        )

        self.assertTrue("nvidia-driver-470" in res_470_no_490)
        self.assertFalse("nvidia-driver-490" in res_470_no_490)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(
            cache, True, res_470_no_490, "nvidia"
        )
        self.assertEqual(
            set(packages), set(["linux-modules-nvidia-470-generic-hwe-20.04"])
        )

        self.assertTrue("nvidia-driver-520" in res_520_only)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(
            cache, True, res_520_only, "nvidia"
        )
        self.assertEqual(
            set(packages), set(["linux-modules-nvidia-520-generic-hwe-20.04"])
        )

    def test_auto_install_filter_custom_pin_multi_gpu(self):
        """auto_install_filter() honors a custom pin across multiple GPUs.

        Regression test: with more than one NVIDIA GPU, discovery for an
        unpinned GPU can re-introduce a higher, non-pinned driver into the
        combined candidate set. The custom pin is resolved once over that
        combined set via the is_custom_pinned_driver flag, so the pinned series
        (here nvidia-driver-390) must win over the higher nvidia-driver-470,
        while unrelated whitelisted packages are kept.
        """
        packages = {
            "nvidia-driver-390": {
                "recommended": True,
                "is_custom_pinned_driver": True,
            },
            "nvidia-driver-470": {"recommended": False},
            "bcmwl-kernel-source": {},
        }
        # cache=None exercises the pure candidate-collapsing path without
        # needing a chroot/apt cache.
        result = UbuntuDrivers.detect.auto_install_filter(
            None, False, packages, get_recommended=False
        )
        self.assertIn("nvidia-driver-390", result)
        self.assertNotIn("nvidia-driver-470", result)
        self.assertIn("bcmwl-kernel-source", result)

        # Sanity check: without the pin flag the higher 470 would win, which is
        # the behaviour this fix prevents.
        packages_no_pin = {
            "nvidia-driver-390": {"recommended": True},
            "nvidia-driver-470": {"recommended": False},
        }
        result_no_pin = UbuntuDrivers.detect.auto_install_filter(
            None, False, packages_no_pin, get_recommended=False
        )
        self.assertIn("nvidia-driver-470", result_no_pin)
        self.assertNotIn("nvidia-driver-390", result_no_pin)

    def test_system_driver_packages_chroot_core_lrm_1(self):
        """system_driver_packages_chroot_core_lrm_1() -lrm vs -core"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-390",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # -updates driver which also should not be recommended

            archive.create_deb(
                "nvidia-driver-450-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-core-450-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Support": "LTSB"},
            )

            archive.create_deb(
                "nvidia-driver-lrm-450-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Support": "LTSB"},
            )

            archive.create_deb(
                "nvidia-driver-450",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-535",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-core-535",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Support": "PB"},
            )

            archive.create_deb(
                "nvidia-driver-lrm-535",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Support": "PB"},
            )

            archive.create_deb(
                "nvidia-driver-535-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-core-535-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Support": "PB"},
            )

            archive.create_deb(
                "nvidia-driver-lrm-535-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Support": "PB"},
            )

            archive.create_deb(
                "nvidia-driver-470",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-core-470",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Support": "LTSB"},
            )

            archive.create_deb(
                "nvidia-driver-lrm-470",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Support": "LTSB"},
            )

            archive.create_deb(
                "nvidia-driver-470-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-core-470-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Support": "LTSB"},
            )

            archive.create_deb(
                "nvidia-driver-lrm-470-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Support": "LTSB"},
            )

            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-headless-no-dkms-450-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-470-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-470",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-535",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-535-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-450-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-470-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-470",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-450-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-450-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-450-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-470-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-470-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-470-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-535-generic",
                dependencies={"Depends": "linux-modules-nvidia-535-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-535-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-535-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-535-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-470-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-470-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-450-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-450-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-535-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-535-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-535-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-535-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-470-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-470-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            target_name = "nvidia-driver-535"
            target_set = {
                "linux-modules-nvidia-535-generic-hwe-20.04",
                "nvidia-driver-lrm-535",
            }
            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            linux_package = UbuntuDrivers.detect.get_linux(cache)
            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-driver-535"
            )
        finally:
            chroot.remove()

        self.assertTrue(target_name in res)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(cache, True, res, "nvidia")
        # LTSB always wins on the server
        self.assertEqual(set(packages), target_set)
        lrm_meta = UbuntuDrivers.detect.get_userspace_lrm_meta(cache, target_name)
        self.assertEqual(lrm_meta, "nvidia-driver-lrm-535")
        self.assertEqual(linux_package, "linux-generic-hwe-20.04")
        # Get the linux-modules-nvidia module for the kernel
        # So we expect the DKMS package as a fallback
        self.assertEqual(modules_package, "linux-modules-nvidia-535-generic-hwe-20.04")

    def test_system_gpgpu_driver_packages_chroot1(self):
        """system_gpgpu_driver_packages() for test package repository"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-390",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # -updates driver which also should not be recommended
            archive.create_deb(
                "nvidia-driver-410",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-340",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            archive.create_deb(
                "nvidia-headless-no-dkms-410",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )
            archive.create_deb(
                "nvidia-headless-no-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            res = UbuntuDrivers.detect.system_gpgpu_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
        finally:
            chroot.remove()
        self.assertTrue("nvidia-driver-410" in res)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(cache, True, res, "nvidia")
        # Assertions have been changed to reflect that detect.already_installed_filter will provide the modules
        # package and metapackage directly, in line with what ubuntu-drivers was doing previously without
        # detect.py's awareness
        self.assertEqual(
            set(packages), set(["nvidia-driver-410", "nvidia-headless-no-dkms-410"])
        )

    def test_system_gpgpu_driver_packages_chroot2(self):
        """system_gpgpu_driver_packages() for test package repository"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-390",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # -updates driver which also should not be recommended
            archive.create_deb(
                "nvidia-driver-410",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-340",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-410",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )
            archive.create_deb(
                "nvidia-headless-no-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-410",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )
            archive.create_deb(
                "nvidia-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-410-generic",
                dependencies={"Depends": "linux-modules-nvidia-410-5.0.0-26-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-410-5.0.0-26-generic",
                dependencies={"Depends": "linux-image-5.0.0-26-generic"},
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-4.15.0-20-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )
            archive.create_deb(
                "linux-image-5.0.0-27-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed-hwe"},
            )
            archive.create_deb(
                "linux-image-5.0.0-20-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed-hwe-edge"},
            )

            # Image metapackages
            archive.create_deb(
                "linux-image-generic",
                dependencies={"Depends": "linux-image-4.15.0-20-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-5.0.0-27-generic"},
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-5.0.0-20-generic"},
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )
            # Header packages
            archive.create_deb(
                "linux-headers-4.15.0-20-generic", extra_tags={"Source": "linux"}
            )
            archive.create_deb(
                "linux-headers-5.0.0-27-generic",
                extra_tags={"Source": "linux-signed-hwe"},
            )
            archive.create_deb(
                "linux-headers-5.0.0-20-generic",
                extra_tags={"Source": "linux-signed-hwe-edge"},
            )

            # Header metapackages
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-5.0.0-27-generic"},
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-headers-generic",
                dependencies={"Depends": "linux-headers-4.15.0-20-generic"},
                extra_tags={"Source": "linux-signed"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-5.0.0-20-generic"},
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )

            # Full metas
            archive.create_deb(
                "linux-generic",
                dependencies={"Depends": "linux-image-generic, linux-headers-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-18.04, "
                    "linux-headers-generic-hwe-18.04"
                },
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={
                    "Depends": "linux-image-generic-hwe-18.04-edge, "
                    "linux-headers-generic-hwe-18.04-edge"
                },
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-4.15.0-20-generic",
                "linux-image-5.0.0-27-generic",
                "linux-image-5.0.0-20-generic",
                "linux-headers-4.15.0-20-generic",
                "linux-headers-5.0.0-27-generic",
                "linux-headers-5.0.0-20-generic",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic",
                "linux-image-generic-hwe-18.04-edge",
                "linux-generic-hwe-18.04",
                "linux-generic",
                "linux-generic-hwe-18.04-edge",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_gpgpu_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            linux_package = UbuntuDrivers.detect.get_linux(cache)
            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-headless-no-dkms-410"
            )
        finally:
            chroot.remove()

        self.assertTrue("nvidia-driver-410" in res)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(cache, True, res, "nvidia")
        # Assertions have been changed to reflect that detect.already_installed_filter will provide the modules
        # package and metapackage directly, in line with what ubuntu-drivers was doing previously without
        # detect.py's awareness
        self.assertEqual(
            set(packages), set(["nvidia-dkms-410", "nvidia-headless-no-dkms-410"])
        )
        self.assertEqual(linux_package, "linux-generic-hwe-18.04")
        # No linux-modules-nvidia module is available for the kernel
        # So we expect the DKMS package as a fallback
        self.assertEqual(modules_package, "nvidia-dkms-410")

    def test_system_gpgpu_driver_packages_chroot3(self):
        """system_gpgpu_driver_packages() for test package repository"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-390",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # -updates driver which also should not be recommended
            archive.create_deb(
                "nvidia-driver-410",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-340",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-410",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )
            archive.create_deb(
                "nvidia-headless-no-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-410",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )
            archive.create_deb(
                "nvidia-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-410-generic",
                dependencies={"Depends": "linux-modules-nvidia-410-4.15.0-20-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-410-4.15.0-20-generic",
                dependencies={"Depends": "linux-image-4.15.0-20-generic"},
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-4.15.0-20-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )
            archive.create_deb(
                "linux-image-5.0.0-27-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed-hwe"},
            )
            archive.create_deb(
                "linux-image-5.0.0-20-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed-hwe-edge"},
            )

            # Image metapackages
            archive.create_deb(
                "linux-image-generic",
                dependencies={"Depends": "linux-image-4.15.0-20-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-5.0.0-27-generic"},
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-5.0.0-20-generic"},
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )
            # Header packages
            archive.create_deb(
                "linux-headers-4.15.0-20-generic", extra_tags={"Source": "linux"}
            )
            archive.create_deb(
                "linux-headers-5.0.0-27-generic",
                extra_tags={"Source": "linux-signed-hwe"},
            )
            archive.create_deb(
                "linux-headers-5.0.0-20-generic",
                extra_tags={"Source": "linux-signed-hwe-edge"},
            )

            # Header metapackages
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-5.0.0-27-generic"},
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-headers-generic",
                dependencies={"Depends": "linux-headers-4.15.0-20-generic"},
                extra_tags={"Source": "linux-signed"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-5.0.0-20-generic"},
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )

            # Full metas
            archive.create_deb(
                "linux-generic",
                dependencies={"Depends": "linux-image-generic, linux-headers-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-18.04, "
                    "linux-headers-generic-hwe-18.04"
                },
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={
                    "Depends": "linux-image-generic-hwe-18.04-edge, "
                    "linux-headers-generic-hwe-18.04-edge"
                },
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-4.15.0-20-generic",
                "linux-headers-4.15.0-20-generic",
                "linux-headers-5.0.0-27-generic",
                "linux-headers-5.0.0-20-generic",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-image-generic",
                "linux-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_gpgpu_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            linux_package = UbuntuDrivers.detect.get_linux(cache)
            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-headless-no-dkms-410"
            )
        finally:
            chroot.remove()

        # Assertions have been changed to reflect that detect.already_installed_filter will provide the modules
        # package and metapackage directly, in line with what ubuntu-drivers was doing previously without detect.py's
        # awareness
        self.assertTrue("nvidia-driver-410" in res)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(cache, True, res, "nvidia")
        self.assertEqual(
            set(packages),
            set(["nvidia-headless-no-dkms-410", "linux-modules-nvidia-410-generic"]),
        )
        self.assertEqual(linux_package, "linux-generic")
        # Get the linux-modules-nvidia module for the kernel
        # So we expect the DKMS package as a fallback
        self.assertEqual(modules_package, "linux-modules-nvidia-410-generic")

    def test_system_gpgpu_driver_packages_chroot4(self):
        """system_gpgpu_driver_packages() for test package repository"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-390",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # -updates driver which also should not be recommended
            archive.create_deb(
                "nvidia-driver-440",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            archive.create_deb(
                "nvidia-driver-435",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-340",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-440",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-435",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-440",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-435",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-440-generic",
                dependencies={"Depends": "linux-modules-nvidia-440-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-generic",
                dependencies={"Depends": "linux-modules-nvidia-435-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-440-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-440-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-435-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_gpgpu_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            linux_package = UbuntuDrivers.detect.get_linux(cache)
            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-headless-no-dkms-440"
            )
        finally:
            chroot.remove()

        # Assertions have been changed to reflect that detect.already_installed_filter will provide the modules
        # package and metapackage directly, in line with what ubuntu-drivers was doing previously without detect.py's
        # awareness
        self.assertTrue("nvidia-driver-440" in res)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(cache, True, res, "nvidia")
        self.assertEqual(
            set(packages),
            set(
                [
                    "nvidia-headless-no-dkms-440",
                    "linux-modules-nvidia-440-generic-hwe-20.04",
                ]
            ),
        )
        self.assertEqual(linux_package, "linux-generic-hwe-20.04")
        # Get the linux-modules-nvidia module for the kernel
        # So we expect the DKMS package as a fallback
        self.assertEqual(modules_package, "linux-modules-nvidia-440-generic-hwe-20.04")

    def test_legacy_nvidia_driver_packages_chroot1(self):
        """legacy_nvidia_driver_packages for test package repository"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-340",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-440-generic",
                dependencies={"Depends": "linux-modules-nvidia-440-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-generic",
                dependencies={"Depends": "linux-modules-nvidia-435-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-440-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-440-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-435-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            linux_package = UbuntuDrivers.detect.get_linux(cache)
            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-340"
            )
        finally:
            chroot.remove()

        self.assertTrue("nvidia-340" in res)
        self.assertEqual(linux_package, "linux-generic-hwe-20.04")
        # Get the linux-modules-nvidia module for the kernel
        # So we expect the DKMS package as a fallback
        self.assertEqual(modules_package, None)

    def test_system_server_driver_packages_chroot1(self):
        """system_gpgpu_driver_packages() server for test package repository"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-390",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # -updates driver which also should not be recommended
            archive.create_deb(
                "nvidia-driver-440",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            archive.create_deb(
                "nvidia-driver-440-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )

            archive.create_deb(
                "nvidia-driver-418-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-435",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-340",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-440",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-440-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-418",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-435",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-440",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-440-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-418",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-435",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-440-generic",
                dependencies={"Depends": "linux-modules-nvidia-440-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-440-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-generic",
                dependencies={"Depends": "linux-modules-nvidia-435-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-440-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-440-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-440-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-435-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_gpgpu_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            linux_package = UbuntuDrivers.detect.get_linux(cache)
            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-driver-418-server"
            )
        finally:
            chroot.remove()

        self.assertTrue("nvidia-driver-418-server" in res)
        packages = UbuntuDrivers.detect.gpgpu_install_filter(cache, True, res, "nvidia")
        # LTSB always wins on the server
        self.assertEqual(
            set(packages),
            set(
                [
                    "nvidia-headless-no-dkms-418-server",
                    "linux-modules-nvidia-418-server-generic-hwe-20.04",
                ]
            ),
        )
        self.assertEqual(linux_package, "linux-generic-hwe-20.04")
        # Get the linux-modules-nvidia module for the kernel
        # So we expect the DKMS package as a fallback
        self.assertEqual(
            modules_package, "linux-modules-nvidia-418-server-generic-hwe-20.04"
        )

    def test_system_open_driver_packages_chroot1(self):
        """system_driver_packages() prefer non-open for test package repository"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-390",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # -updates driver which also should not be recommended
            archive.create_deb(
                "nvidia-driver-440",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            archive.create_deb(
                "nvidia-driver-440-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )

            archive.create_deb(
                "nvidia-driver-418-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-435",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            archive.create_deb(
                "nvidia-driver-515",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-515-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-520",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )

            archive.create_deb(
                "nvidia-driver-520-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-340",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-440",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-515",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-515-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-520",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-520-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-440-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-418",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-435",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-440",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-515",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-515-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-520",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-520-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-440-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-418",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-435",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules

            archive.create_deb(
                "linux-modules-nvidia-520-generic",
                dependencies={"Depends": "linux-modules-nvidia-520-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-515-generic",
                dependencies={"Depends": "linux-modules-nvidia-515-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-520-generic",
                dependencies={"Depends": "linux-modules-nvidia-520-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-generic",
                dependencies={"Depends": "linux-modules-nvidia-440-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-515-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-520-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-440-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-generic",
                dependencies={"Depends": "linux-modules-nvidia-435-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-440-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-440-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-515-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-515-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-520-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-520-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-440-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-435-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-435-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            linux_package = UbuntuDrivers.detect.get_linux(cache)
            packages = UbuntuDrivers.detect.auto_install_filter(
                cache, True, res, "nvidia"
            )

            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-driver-515"
            )
        finally:
            chroot.remove()

        self.assertTrue("nvidia-driver-515" in res)
        self.assertEqual(linux_package, "linux-generic-hwe-20.04")

        # PB always wins against NFB. Non-open wins against -open
        self.assertEqual(
            set(packages),
            set(["nvidia-driver-515", "linux-modules-nvidia-515-generic-hwe-20.04"]),
        )
        self.assertEqual(linux_package, "linux-generic-hwe-20.04")
        # Get the linux-modules-nvidia module for the kernel
        self.assertEqual(modules_package, "linux-modules-nvidia-515-generic-hwe-20.04")

    def test_system_open_driver_packages_chroot2(self):
        """system_gpgpu_driver_packages() prefer non-open for test package repository"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-390",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # -updates driver which also should not be recommended
            archive.create_deb(
                "nvidia-driver-440",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            archive.create_deb(
                "nvidia-driver-440-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )

            archive.create_deb(
                "nvidia-driver-418-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "LTSB",
                },
            )

            archive.create_deb(
                "nvidia-driver-515",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-515-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-525",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-525-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-525-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-525-server-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )
            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-340",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-440",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-515",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-515-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-525",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-525-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-525-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-525-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-440-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-418",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-440",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-515",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-515-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-525",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-525-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-525-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-525-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-440-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-418-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-418",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-390",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-515-generic",
                dependencies={"Depends": "linux-modules-nvidia-515-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-525-generic",
                dependencies={"Depends": "linux-modules-nvidia-525-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-generic",
                dependencies={"Depends": "linux-modules-nvidia-440-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-515-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-525-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-525-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-525-server-open-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-440-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-440-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-440-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-515-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-515-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-525-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-525-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-525-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-525-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-525-server-open-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-525-server-open-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-440-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-440-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-418-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-418-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-390-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-390-5.4.0-25-generic"},
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_gpgpu_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            linux_package = UbuntuDrivers.detect.get_linux(cache)
            packages = UbuntuDrivers.detect.auto_install_filter(
                cache, True, res, "nvidia"
            )

            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-driver-525-server"
            )
        finally:
            chroot.remove()

        self.assertTrue("nvidia-driver-525-server" in res)
        self.assertEqual(linux_package, "linux-generic-hwe-20.04")

        # PB always wins against NFB. Non-open wins against -open
        self.assertEqual(
            set(packages),
            set(
                [
                    "linux-modules-nvidia-525-server-generic-hwe-20.04",
                    "nvidia-headless-no-dkms-525-server",
                    "nvidia-driver-525-server",
                ]
            ),
        )
        self.assertEqual(linux_package, "linux-generic-hwe-20.04")
        # Get the linux-modules-nvidia module for the kernel
        self.assertEqual(
            modules_package, "linux-modules-nvidia-525-server-generic-hwe-20.04"
        )

    def test_system_open_driver_packages_chroot3(self):
        """system_gpgpu_driver_packages() prefer open for nvidia 560 driver package repository"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-515",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-515-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            # set 560 as PB to contend with another PB (515)
            archive.create_deb(
                "nvidia-driver-560",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-560-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-560-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-560-server-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )
            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-headless-no-dkms-515",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-515-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-560",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-560-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-560-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-560-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-515",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-515-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-560",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-560-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-560-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-560-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-515-generic",
                dependencies={"Depends": "linux-modules-nvidia-515-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-generic",
                dependencies={"Depends": "linux-modules-nvidia-560-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-515-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-server-open-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-515-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-515-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-560-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-560-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-server-open-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-560-server-open-5.4.0-25-generic"
                },
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_gpgpu_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            packages = UbuntuDrivers.detect.auto_install_filter(
                cache, True, res, "nvidia"
            )

            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-driver-560-server-open"
            )
        finally:
            chroot.remove()

        self.assertTrue("nvidia-driver-560-server-open" in res)

        self.assertEqual(
            set(packages),
            set(
                [
                    "linux-modules-nvidia-560-server-open-generic-hwe-20.04",
                    "nvidia-headless-no-dkms-560-server-open",
                    "nvidia-driver-560-server-open",
                ]
            ),
        )
        # Get the linux-modules-nvidia module for the kernel
        self.assertEqual(
            modules_package, "linux-modules-nvidia-560-server-open-generic-hwe-20.04"
        )

    def test_system_open_driver_packages_chroot4(self):
        """system_gpgpu_driver_packages() prefer prefere PB over NFB"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-550",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-550-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-550-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-550-server-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-560",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )

            archive.create_deb(
                "nvidia-driver-560-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )

            archive.create_deb(
                "nvidia-driver-560-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )

            archive.create_deb(
                "nvidia-driver-560-server-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )
            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-headless-no-dkms-550",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-550-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-550-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-550-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-550",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-550-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-550-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-550-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-560",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-560-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-560-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-560-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-560",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-560-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-560-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-560-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-560-generic",
                dependencies={"Depends": "linux-modules-nvidia-560-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-server-open-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-generic",
                dependencies={"Depends": "linux-modules-nvidia-560-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-server-open-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-50-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-550-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-550-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-server-open-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-550-server-open-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-560-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-560-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-server-open-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-560-server-open-5.4.0-25-generic"
                },
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_gpgpu_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            packages = UbuntuDrivers.detect.auto_install_filter(
                cache, True, res, "nvidia"
            )

            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-driver-550-server"
            )
        finally:
            chroot.remove()

        self.assertTrue("nvidia-driver-550-server" in res)

        # PB always wins against NFB. open wins against non-open
        self.assertEqual(
            set(packages),
            set(
                [
                    "linux-modules-nvidia-550-server-generic-hwe-20.04",
                    "nvidia-headless-no-dkms-550-server",
                    "nvidia-driver-550-server",
                ]
            ),
        )
        # Get the linux-modules-nvidia module for the kernel
        self.assertEqual(
            modules_package, "linux-modules-nvidia-550-server-generic-hwe-20.04"
        )

    def test_system_open_driver_packages_chroot5(self):
        """system_gpgpu_driver_packages() check XB-Prefere-Variant field"""

        # This test uses Support levels different than the real packages have

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-550",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                    "Prefer-Variant": "Open",
                },
            )

            archive.create_deb(
                "nvidia-driver-550-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                    "Prefer-Variant": "Open",
                },
            )

            archive.create_deb(
                "nvidia-driver-550-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                    "Prefer-Variant": "Open",
                },
            )

            archive.create_deb(
                "nvidia-driver-550-server-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                    "Prefer-Variant": "Open",
                },
            )

            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-headless-no-dkms-550",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-550-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-550-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-550-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-550",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-550-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-550-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-550-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-550-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-server-open-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-50-generic-hwe-20.04",
                dependencies={"Depends": "linux-modules-nvidia-550-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-server-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-550-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-server-open-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-modules-nvidia-550-server-open-5.4.0-25-generic"
                },
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_gpgpu_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            packages = UbuntuDrivers.detect.auto_install_filter(
                cache, True, res, "nvidia"
            )

            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-driver-550-server-open"
            )
        finally:
            chroot.remove()

        self.assertTrue("nvidia-driver-550-server-open" in res)

        # PB always wins against NFB. open wins against non-open
        self.assertEqual(
            set(packages),
            set(
                [
                    "linux-modules-nvidia-550-server-open-generic-hwe-20.04",
                    "nvidia-headless-no-dkms-550-server-open",
                    "nvidia-driver-550-server-open",
                ]
            ),
        )
        # Get the linux-modules-nvidia module for the kernel
        self.assertEqual(
            modules_package, "linux-modules-nvidia-550-server-open-generic-hwe-20.04"
        )

    def test_system_virtual_driver_packages_chroot(self):
        """system_gpgpu_driver_packages() handles linux-image-virtual"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-550",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-550-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-550-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-550-server-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "PB",
                },
            )

            archive.create_deb(
                "nvidia-driver-560",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )

            archive.create_deb(
                "nvidia-driver-560-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )

            archive.create_deb(
                "nvidia-driver-560-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )

            archive.create_deb(
                "nvidia-driver-560-server-open",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={
                    "Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)",
                    "Support": "NFB",
                },
            )
            # driver package which supports multiple ABIs
            archive.create_deb(
                "nvidia-headless-no-dkms-550",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-550-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-550-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-550-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-550",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-550-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-550-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-550-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-560",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-560-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-560-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-headless-no-dkms-560-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-560",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-560-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-560-server",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            archive.create_deb(
                "nvidia-dkms-560-server-open",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
                extra_tags={},
            )

            # Linux nvidia modules
            archive.create_deb(
                "linux-modules-nvidia-560-generic",
                dependencies={"Depends": "linux-modules-nvidia-560-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-server-open-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-generic",
                dependencies={"Depends": "linux-modules-nvidia-560-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-server-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-server-open-5.4.0-25-generic",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={},
            )

            # Linux nvidia modules hwe-20.04 flavours
            archive.create_deb(
                "linux-modules-nvidia-550-generic",
                dependencies={"Depends": "linux-modules-nvidia-550-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-550-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-550-server-open-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-550-server-open-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-generic",
                dependencies={"Depends": "linux-modules-nvidia-560-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-server-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-560-server-5.4.0-25-generic"
                },
                extra_tags={},
            )

            archive.create_deb(
                "linux-modules-nvidia-560-server-open-generic",
                dependencies={
                    "Depends": "linux-modules-nvidia-560-server-open-5.4.0-25-generic"
                },
                extra_tags={},
            )

            # Image packages
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-virtual",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-virtual",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-headers-virtual",
                "linux-image-virtual",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            res = UbuntuDrivers.detect.system_gpgpu_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
            packages = UbuntuDrivers.detect.auto_install_filter(
                cache, True, res, "nvidia"
            )

            modules_package = UbuntuDrivers.detect.get_linux_modules_metapackage(
                cache, "nvidia-driver-550-server"
            )
        finally:
            chroot.remove()

        self.assertTrue("nvidia-driver-550-server" in res)

        self.assertEqual(
            set(packages),
            set(
                [
                    "nvidia-headless-no-dkms-550-server",
                    "linux-modules-nvidia-550-server-generic",
                    "nvidia-driver-550-server",
                ]
            ),
        )
        # Get the linux-modules-nvidia module for the kernel
        self.assertEqual(modules_package, "linux-modules-nvidia-550-server-generic")

    def test_system_device_specific_metapackages_chroot1(self):
        """system_device_specific_metapackages() for test package repository"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # SKU specific package for our hardware
            archive.create_deb(
                "oem-pistacchio-meta",
                extra_tags={
                    "Modaliases": "meta(dmi:*pnXPS137390:*, pci:*sv00001028sd00000962*)",
                    "Midr": "implementer:0x4e,part_number:0x010",
                },
            )
            archive.create_deb(
                "oem-wasabi-meta",
                extra_tags={"Midr": "implementer:0x4e,part_number:0x010"},
            )
            archive.create_deb(
                "oem-implementer-meta",
                extra_tags={"Midr": "implementer:0x4e"},
            )
            archive.create_deb(
                "oem-nonmatching-meta",
                extra_tags={"Midr": "implementer:0x4e,part_number:0xd4f"},
            )
            archive.create_deb(
                "midr-wasabi",
                extra_tags={"Midr": "implementer:0x4e,part_number:0x010"},
            )

            identification_dir = os.path.join(
                self.umockdev.get_sys_dir(),
                "devices",
                "system",
                "cpu",
                "cpu0",
                "regs",
                "identification",
            )
            os.makedirs(identification_dir)
            with open(os.path.join(identification_dir, "midr_el1"), "w") as midr_file:
                midr_file.write("0x000000004e0f0100\n")

            chroot.add_repository(archive.path, True, False)
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            res = UbuntuDrivers.detect.system_device_specific_metapackages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
        finally:
            chroot.remove()
        self.assertEqual(
            set(res),
            {"oem-pistacchio-meta", "oem-wasabi-meta", "oem-implementer-meta"},
        )
        self.assertEqual(res["oem-wasabi-meta"]["midr"], "0x000000004e0f0100")
        self.assertEqual(res["oem-wasabi-meta"]["midr_syspath"], identification_dir)
        self.assertNotIn("syspath", res["oem-wasabi-meta"])
        self.assertEqual(res["oem-pistacchio-meta"]["midr"], "0x000000004e0f0100")
        self.assertEqual(res["oem-pistacchio-meta"]["midr_syspath"], identification_dir)
        self.assertEqual(res["oem-pistacchio-meta"]["modalias"], "dmi:aaapnXPS137390:a")
        self.assertTrue(
            res["oem-pistacchio-meta"]["syspath"].endswith("/devices/pistacchio")
        )

    def test_system_driver_packages_bad_encoding(self):
        """system_driver_packages() with badly encoded Packages index"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()

            # add a package entry with a broken encoding
            with open(os.path.join(archive.path, "Packages"), "ab") as f:
                f.write(
                    b"""
Package: broken
Architecture: all
Priority: optional
Version: 1
Maintainer: Test A\xebB User <test@example.com>
Filename: ./vanilla_1_all.deb
Description: broken \xeb encoding
"""
                )
            chroot.add_repository(archive.path, True, False)
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            res = UbuntuDrivers.detect.system_driver_packages(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
        finally:
            chroot.remove()

        self.assertEqual(
            set(res),
            set(
                [
                    "chocolate",
                    "vanilla",
                    "nvidia-driver-xxx",
                    "neapolitan",
                    "tuttifrutti",
                    "stracciatella",
                ]
            ),
        )

    def test_system_driver_packages_detect_plugins(self):
        """system_driver_packages() includes custom detection plugins"""

        with open(os.path.join(self.plugin_dir, "extra.py"), "w") as f:
            f.write('def detect(apt): return ["coreutils", "no_such_package"]\n')

        res = UbuntuDrivers.detect.system_driver_packages(
            sys_path=self.umockdev.get_sys_dir()
        )
        self.assertTrue("coreutils" in res, list(res.keys()))
        self.assertEqual(
            res["coreutils"], {"free": True, "from_distro": True, "plugin": "extra.py"}
        )

    def test_system_device_drivers_chroot(self):
        """system_device_drivers() for test package repository"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            # older applicable driver which is not the recommended one
            archive.create_deb(
                "nvidia-driver-440",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            # -updates driver which also should not be recommended
            archive.create_deb(
                "nvidia-driver-450",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )

            # -experimental driver which also should not be recommended
            archive.create_deb(
                "nvidia-driver-450-server",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            chroot.add_repository(archive.path, True, False)
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            res = UbuntuDrivers.detect.system_device_drivers(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
        finally:
            chroot.remove()

        white = "/sys/devices/white"
        black = "/sys/devices/black"
        graphics = "/sys/devices/graphics"
        self.assertEqual(len(res), 6)  # the three devices above + 3 fake devices
        self.assertEqual(
            set([os.path.basename(d) for d in res]),
            set(["white", "purple", "aubergine", "orange", "graphics", "black"]),
        )

        white_dict = [value for key, value in res.items() if key.endswith(white)][0]
        black_dict = [value for key, value in res.items() if key.endswith(black)][0]
        graphics_dict = [value for key, value in res.items() if key.endswith(graphics)][
            0
        ]

        self.assertEqual(
            white_dict,
            {
                "modalias": "pci:v00001234d00sv00000001sd00bc00sc00i00",
                "drivers": {
                    "vanilla": {
                        "free": True,
                        "from_distro": False,
                        "support": None,
                        "open_preferred": False,
                    }
                },
            },
        )

        self.assertEqual(
            black_dict,
            {
                "modalias": "usb:v9876dABCDsv01sd02bc00sc01i05",
                "drivers": {
                    "chocolate": {
                        "free": True,
                        "from_distro": False,
                        "support": None,
                        "open_preferred": False,
                    }
                },
            },
        )

        self.assertEqual(graphics_dict["modalias"], modalias_nv)
        self.assertTrue("nvidia" in graphics_dict["vendor"].lower())
        self.assertTrue("GeForce" in graphics_dict["model"])

        # should contain nouveau driver
        self.assertEqual(
            graphics_dict["drivers"]["nvidia-driver-450"],
            {
                "free": False,
                "from_distro": False,
                "recommended": True,
                "support": None,
                "open_preferred": False,
            },
        )
        self.assertEqual(
            graphics_dict["drivers"]["nvidia-driver-440"],
            {
                "free": False,
                "from_distro": False,
                "recommended": False,
                "support": None,
                "open_preferred": False,
            },
        )
        self.assertEqual(
            graphics_dict["drivers"]["nvidia-driver-450-server"],
            {
                "free": False,
                "from_distro": False,
                "recommended": False,
                "support": None,
                "open_preferred": False,
            },
        )
        self.assertEqual(
            graphics_dict["drivers"]["xserver-xorg-video-nouveau"],
            {"free": True, "from_distro": True, "recommended": False, "builtin": True},
        )
        self.assertEqual(
            len(graphics_dict["drivers"]), 5, list(graphics_dict["drivers"].keys())
        )

    def test_system_device_drivers_detect_plugins(self):
        """system_device_drivers() includes custom detection plugins"""

        with open(os.path.join(self.plugin_dir, "extra.py"), "w") as f:
            f.write('def detect(apt): return ["coreutils", "no_such_package"]\n')

        res = UbuntuDrivers.detect.system_device_drivers(
            sys_path=self.umockdev.get_sys_dir()
        )
        self.assertTrue("extra.py" in res, list(res.keys()))
        self.assertEqual(
            res["extra.py"],
            {"drivers": {"coreutils": {"free": True, "from_distro": True}}},
        )

    def test_system_device_drivers_manual_install(self):
        """system_device_drivers() for a manually installed nvidia driver"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            chroot.add_repository(archive.path, True, False)
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)

            # add a wrapper modinfo binary
            with open(os.path.join(chroot.path, "modinfo"), "w") as f:
                f.write(
                    """#!/bin/sh -e
if [ "$1" = nvidia ]; then
    echo "filename:  /some/path/nvidia.ko"
    exit 0
fi
exec /sbin/modinfo "$@"
"""
                )
            os.chmod(os.path.join(chroot.path, "modinfo"), 0o755)
            orig_path = os.environ["PATH"]
            os.environ["PATH"] = "%s:%s" % (chroot.path, os.environ["PATH"])

            res = UbuntuDrivers.detect.system_device_drivers(
                cache, sys_path=self.umockdev.get_sys_dir()
            )
        finally:
            chroot.remove()
            os.environ["PATH"] = orig_path

        graphics = "/sys/devices/graphics"
        graphics_dict = [value for key, value in res.items() if key.endswith(graphics)][
            0
        ]
        self.assertEqual(graphics_dict["modalias"], modalias_nv)
        self.assertTrue(graphics_dict["manual_install"])

        # should still show the drivers
        self.assertGreater(len(graphics_dict["drivers"]), 1)

    def test_auto_install_filter(self):
        """auto_install_filter()"""

        self.assertEqual(UbuntuDrivers.detect.auto_install_filter(None, True, {}), [])

        pkgs = {
            "bcmwl-kernel-source": {},
            "nvidia-driver-xxx": {},
            "fglrx-updates": {},
            "pvr-omap4-egl": {},
        }

        self.assertEqual(
            set(UbuntuDrivers.detect.auto_install_filter(None, True, pkgs)),
            set(["bcmwl-kernel-source", "pvr-omap4-egl", "nvidia-driver-xxx"]),
        )

        # should not include non-recommended variants
        pkgs = {
            "bcmwl-kernel-source": {},
            "nvidia-driver-xxx": {"recommended": False},
            "nvidia-173": {"recommended": True},
        }
        self.assertEqual(
            set(UbuntuDrivers.detect.auto_install_filter(None, True, pkgs)),
            set(["bcmwl-kernel-source", "nvidia-173"]),
        )

    def test_gpgpu_install_filter(self):
        """gpgpu_install_filter()"""
        # gpgpu driver[:version][,driver[:version]]
        self.assertEqual(
            set(UbuntuDrivers.detect.gpgpu_install_filter(None, True, {}, "nvidia")),
            set([]),
        )

        pkgs = {
            "nvidia-driver-390": {"recommended": True},
            "nvidia-driver-410": {},
            "nvidia-driver-340": {"recommended": False},
        }

        # Nothing is specified, we return the recommended driver
        self.assertEqual(
            set(UbuntuDrivers.detect.gpgpu_install_filter(None, True, pkgs, "nvidia")),
            set(["nvidia-driver-390"]),
        )

        # We specify that we want nvidia 410
        pkgs = {
            "nvidia-driver-390": {"recommended": True},
            "nvidia-driver-410": {},
            "nvidia-driver-340": {"recommended": False},
        }
        self.assertEqual(
            set(UbuntuDrivers.detect.gpgpu_install_filter(None, True, pkgs, "410")),
            set(["nvidia-driver-410"]),
        )

        self.assertEqual(
            set(
                UbuntuDrivers.detect.gpgpu_install_filter(
                    None, True, pkgs, "nvidia:410"
                )
            ),
            set(["nvidia-driver-410"]),
        )

        # Now with multiple drivers (to be implemented in the future)
        self.assertEqual(
            set(
                UbuntuDrivers.detect.gpgpu_install_filter(
                    None, True, pkgs, "nvidia:410,amdgpu:284"
                )
            ),
            set(["nvidia-driver-410"]),
        )

        # Specify the same nvidia driver twice, just to break things
        self.assertEqual(
            UbuntuDrivers.detect.gpgpu_install_filter(
                None, True, pkgs, "nvidia:410,nvidia:390"
            ),
            [],
        )

        # More incorrect values
        self.assertEqual(
            UbuntuDrivers.detect.gpgpu_install_filter(None, True, pkgs, "nv:410"), []
        )

        self.assertEqual(
            UbuntuDrivers.detect.gpgpu_install_filter(None, True, pkgs, ":410"), []
        )

        self.assertEqual(
            UbuntuDrivers.detect.gpgpu_install_filter(
                None, True, pkgs, "nvidia-driver:410"
            ),
            [],
        )

        # When an explicit flavour is requested without a variant suffix and
        # the matched metapackage prefers the open variant (Prefer-Variant:
        # Open, reflected by open_preferred), the "-open" counterpart must be
        # selected instead (LP: honor packaging preference).
        pkgs_open = {
            "nvidia-driver-595": {"open_preferred": True},
            "nvidia-driver-595-open": {"open_preferred": True},
        }
        self.assertEqual(
            set(
                UbuntuDrivers.detect.gpgpu_install_filter(
                    None, True, pkgs_open, "nvidia:595"
                )
            ),
            set(["nvidia-driver-595-open"]),
        )
        # Asking explicitly for the open variant still works
        self.assertEqual(
            set(
                UbuntuDrivers.detect.gpgpu_install_filter(
                    None, True, pkgs_open, "nvidia:595-open"
                )
            ),
            set(["nvidia-driver-595-open"]),
        )
        # If the closed metapackage does not prefer open, it is kept as-is
        pkgs_closed = {
            "nvidia-driver-470": {"open_preferred": False},
            "nvidia-driver-470-open": {"open_preferred": False},
        }
        self.assertEqual(
            set(
                UbuntuDrivers.detect.gpgpu_install_filter(
                    None, True, pkgs_closed, "nvidia:470"
                )
            ),
            set(["nvidia-driver-470"]),
        )

    def test_gpgpu_install_includes_nvidia_utils(self):
        driver = "nvidia-driver-580-server-open"
        headless = "nvidia-headless-no-dkms-580-server-open"
        modules = "linux-modules-nvidia-580-server-open-generic"
        dkms = "nvidia-dkms-580-server-open"
        utils = "nvidia-utils-580-server"
        packages = {driver: {"metapackage": headless, "recommended": True}}

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            archive = gen_fakearchive()
            archive.create_deb(driver)
            headless_deb = archive.create_deb(headless)
            modules_deb = archive.create_deb(modules)
            archive.create_deb(dkms)
            utils_deb = archive.create_deb(utils)
            archive.create_deb("nvidia-utils-580")
            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            self.assertIn(utils, cache)

            install_filter = UbuntuDrivers.detect.gpgpu_install_filter
            with self.subTest("DKMS not allowed"), patch.object(
                UbuntuDrivers.detect, "get_linux_modules_metapackage", return_value=dkms
            ):
                self.assertEqual(install_filter(cache, False, packages, ""), [])

            with patch.object(
                UbuntuDrivers.detect,
                "get_linux_modules_metapackage",
                return_value=modules,
            ):
                expected = [headless, modules, utils]
                for requested in ("", "nvidia:580-server-open"):
                    with self.subTest("fresh install", requested=requested):
                        self.assertCountEqual(
                            install_filter(cache, False, packages, requested), expected
                        )

                chroot.install_debfile(headless_deb)
                chroot.install_debfile(modules_deb)
                with self.subTest("missing utility on rerun"):
                    self.assertEqual(
                        install_filter(apt_pkg.Cache(None), False, packages, ""),
                        [utils],
                    )

                chroot.install_debfile(utils_deb)
                cache = apt_pkg.Cache(None)
                with self.subTest("complete install"):
                    self.assertEqual(install_filter(cache, False, packages, ""), [])
                    self.assertCountEqual(
                        install_filter(
                            cache, False, packages, "", filter_installed=False
                        ),
                        expected,
                    )
        finally:
            chroot.remove()

    def test_already_installed_filter_filter_installed_false(self):
        """already_installed_filter(filter_installed=False) must not wipe
        the install list to [] just because the metapackage is already
        installed"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            deb_path = archive.create_deb(
                "nvidia-driver-410",
                dependencies={"Depends": "xorg-video-abi-4"},
                extra_tags={"Modaliases": "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*)"},
            )
            archive.create_deb(
                "nvidia-headless-no-dkms-410",
                dependencies={"Depends": "xorg-video-abi-3 | xorg-video-abi-4"},
            )

            chroot.add_repository(archive.path, True, False)
            chroot.install_debfile(deb_path, force_depends=True)

            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)

            pkgs = {
                "nvidia-headless-no-dkms-410": {
                    "metapackage": "nvidia-driver-410",
                    "recommended": True,
                },
            }

            wiped = UbuntuDrivers.detect.already_installed_filter(
                cache, pkgs, True, gpgpu=True
            )
            self.assertEqual(wiped, [])

            kept = UbuntuDrivers.detect.already_installed_filter(
                cache, pkgs, True, gpgpu=True, filter_installed=False
            )
            self.assertEqual(
                set(kept),
                set(["nvidia-headless-no-dkms-410", "nvidia-driver-410"]),
            )
        finally:
            chroot.remove()

    def test_system_driver_packages_freeonly(self):
        """system_driver_packages() returns only free packages"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            archive = gen_fakearchive()
            chroot.add_repository(archive.path, True, False)

            # # Overwrite sources list generate by aptdaemon testsuite to add
            # # options to apt and ignore unsigned repository
            # sources_list = os.path.join(chroot.path, 'etc/apt/sources.list')
            # with open(sources_list, 'w') as f:
            #     f.write(archive.apt_source)

            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)

            res = set(
                UbuntuDrivers.detect.system_driver_packages(
                    cache, sys_path=self.umockdev.get_sys_dir(), freeonly=True
                )
            )
        finally:
            chroot.remove()

        self.assertEqual(res, set(["stracciatella", "vanilla", "chocolate"]))

    def test_system_device_drivers_freeonly(self):
        """system_device_drivers() returns only devices with free drivers"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            archive = gen_fakearchive()
            chroot.add_repository(archive.path, True, False)

            # # Overwrite sources list generate by aptdaemon testsuite to add
            # # options to apt and ignore unsigned repository
            # sources_list = os.path.join(chroot.path, 'etc/apt/sources.list')
            # with open(sources_list, 'w') as f:
            #     f.write(archive.apt_source)

            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)

            res = UbuntuDrivers.detect.system_device_drivers(
                cache, sys_path=self.umockdev.get_sys_dir(), freeonly=True
            )
        finally:
            chroot.remove()
        # Leave 'graphics' out, since it's covered by nvidia
        self.assertEqual(
            set([os.path.basename(d) for d in res]), set(["black", "white", "orange"])
        )

    @unittest.skip(reason="fails after updating aptdaemon to 2.0.1 in Plucky")
    def test_detect_plugin_packages(self):
        """detect_plugin_packages()"""

        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            chroot.add_repository(archive.path, True, False)

            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)

            self.assertEqual(UbuntuDrivers.detect.detect_plugin_packages(cache), {})

            self._gen_detect_plugins()
            # suppress logging the deliberate errors in our test plugins to
            # stderr
            logging.getLogger().setLevel(logging.CRITICAL)
            self.assertEqual(
                UbuntuDrivers.detect.detect_plugin_packages(cache),
                {"special.py": ["special"]},
            )

            os.mkdir(os.path.join(self.umockdev.get_sys_dir(), "pickyon"))
            self.assertEqual(
                UbuntuDrivers.detect.detect_plugin_packages(cache),
                {"special.py": ["special"], "picky.py": ["picky"]},
            )
        finally:
            logging.getLogger().setLevel(logging.INFO)
            chroot.remove()

    def _gen_detect_plugins(self):
        """Generate some custom detection plugins in self.plugin_dir."""

        with open(os.path.join(self.plugin_dir, "special.py"), "w") as f:
            f.write(
                'def detect(apt): return ["special", "special-uninst", "special-unavail"]\n'
            )
        with open(os.path.join(self.plugin_dir, "syntax.py"), "w") as f:
            f.write("def detect(apt): a = =\n")
        with open(os.path.join(self.plugin_dir, "empty.py"), "w") as f:
            f.write("def detect(apt): return []\n")
        with open(os.path.join(self.plugin_dir, "badreturn.py"), "w") as f:
            f.write('def detect(apt): return "strawberry"\n')
        with open(os.path.join(self.plugin_dir, "badreturn2.py"), "w") as f:
            f.write("def detect(apt): return 1\n")
        with open(os.path.join(self.plugin_dir, "except.py"), "w") as f:
            f.write("def detect(apt): 1/0\n")
        with open(os.path.join(self.plugin_dir, "nodetect.py"), "w") as f:
            f.write("def foo(): assert False\n")
        with open(os.path.join(self.plugin_dir, "bogus"), "w") as f:
            f.write("I am not a plugin")
        with open(os.path.join(self.plugin_dir, "picky.py"), "w") as f:
            f.write(
                """import os, os.path

def detect(apt):
    if os.path.exists("/sys/pickyon"):
        return ["picky"]
"""
            )

    def test_get_linux_headers_chroot(self):
        """get_linux_headers() for test package repository"""
        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            archive.create_deb(
                "linux-image-3.2.0-23-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux"},
            )
            archive.create_deb(
                "linux-image-3.2.0-33-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux"},
            )
            archive.create_deb(
                "linux-image-3.5.0-18-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-lts-quantal"},
            )
            archive.create_deb(
                "linux-image-3.5.0-19-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-lts-quantal"},
            )

            archive.create_deb(
                "linux-headers-3.2.0-23-generic", extra_tags={"Source": "linux"}
            )
            archive.create_deb(
                "linux-headers-3.2.0-33-generic", extra_tags={"Source": "linux"}
            )
            archive.create_deb(
                "linux-headers-3.5.0-18-generic",
                extra_tags={"Source": "linux-lts-quantal"},
            )
            archive.create_deb(
                "linux-headers-3.5.0-19-generic",
                extra_tags={"Source": "linux-lts-quantal"},
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={"Depends": "linux-image-3.2.0-33-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-image-generic-lts-quantal",
                dependencies={"Depends": "linux-image-3.5.0-19-generic"},
                extra_tags={"Source": "linux-meta-lts-quantal"},
            )

            archive.create_deb(
                "linux-headers-generic",
                dependencies={"Depends": "linux-headers-3.2.0-33-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-lts-quantal",
                dependencies={"Depends": "linux-headers-3.5.0-19-generic"},
                extra_tags={"Source": "linux-meta-lts-quantal"},
            )

            archive.create_deb(
                "linux-generic",
                dependencies={
                    "Depends": "linux-image-generic, " "linux-headers-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-lts-quantal",
                dependencies={
                    "Depends": "linux-image-generic-lts-quantal, "
                    "linux-headers-generic-lts-quantal"
                },
                extra_tags={"Source": "linux-meta-lts-quantal"},
            )

            chroot.add_repository(archive.path, True, False)
            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)
            linux_headers = UbuntuDrivers.detect.get_linux_headers(cache)
            self.assertEqual(linux_headers, "")

            # Install kernel packages
            for pkg in (
                "linux-image-3.2.0-23-generic",
                "linux-image-3.2.0-33-generic",
                "linux-image-3.5.0-18-generic",
                "linux-image-3.5.0-19-generic",
                "linux-headers-3.2.0-23-generic",
                "linux-headers-3.2.0-33-generic",
                "linux-headers-3.5.0-18-generic",
                "linux-headers-3.5.0-19-generic",
                "linux-image-generic",
                "linux-image-generic-lts-quantal",
                "linux-headers-generic",
                "linux-headers-generic-lts-quantal",
                "linux-generic",
                "linux-generic-lts-quantal",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            linux_headers = UbuntuDrivers.detect.get_linux_headers(cache)
            self.assertEqual(linux_headers, "linux-headers-generic-lts-quantal")
        finally:
            chroot.remove()

    def test_get_linux_chroot(self):
        """get_linux() for test package repository"""
        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            archive.create_deb(
                "linux-image-3.2.0-23-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux"},
            )
            archive.create_deb(
                "linux-image-3.2.0-33-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux"},
            )
            archive.create_deb(
                "linux-image-3.5.0-18-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-lts-quantal"},
            )
            archive.create_deb(
                "linux-image-3.5.0-19-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-lts-quantal"},
            )

            archive.create_deb(
                "linux-headers-3.2.0-23-generic", extra_tags={"Source": "linux"}
            )
            archive.create_deb(
                "linux-headers-3.2.0-33-generic", extra_tags={"Source": "linux"}
            )
            archive.create_deb(
                "linux-headers-3.5.0-18-generic",
                extra_tags={"Source": "linux-lts-quantal"},
            )
            archive.create_deb(
                "linux-headers-3.5.0-19-generic",
                extra_tags={"Source": "linux-lts-quantal"},
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={"Depends": "linux-image-3.2.0-33-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-image-generic-lts-quantal",
                dependencies={"Depends": "linux-image-3.5.0-19-generic"},
                extra_tags={"Source": "linux-meta-lts-quantal"},
            )

            archive.create_deb(
                "linux-headers-generic",
                dependencies={"Depends": "linux-headers-3.2.0-33-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-lts-quantal",
                dependencies={"Depends": "linux-headers-3.5.0-19-generic"},
                extra_tags={"Source": "linux-meta-lts-quantal"},
            )

            archive.create_deb(
                "linux-generic",
                dependencies={
                    "Depends": "linux-image-generic, " "linux-headers-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-lts-quantal",
                dependencies={
                    "Depends": "linux-image-generic-lts-quantal, "
                    "linux-headers-generic-lts-quantal"
                },
                extra_tags={"Source": "linux-meta-lts-quantal"},
            )

            chroot.add_repository(archive.path, True, False)

            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            linux = UbuntuDrivers.detect.get_linux(cache)
            self.assertEqual(linux, "")

            # Install kernel packages
            for pkg in (
                "linux-image-3.2.0-23-generic",
                "linux-image-3.2.0-33-generic",
                "linux-image-3.5.0-18-generic",
                "linux-image-3.5.0-19-generic",
                "linux-headers-3.2.0-23-generic",
                "linux-headers-3.2.0-33-generic",
                "linux-headers-3.5.0-18-generic",
                "linux-headers-3.5.0-19-generic",
                "linux-image-generic",
                "linux-image-generic-lts-quantal",
                "linux-headers-generic",
                "linux-headers-generic-lts-quantal",
                "linux-generic",
                "linux-generic-lts-quantal",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            linux = UbuntuDrivers.detect.get_linux(cache)
            self.assertEqual(linux, "linux-generic-lts-quantal")
        finally:
            chroot.remove()


class DmidecodeModaliasTest(unittest.TestCase):
    """Test the dmidecode-based processor modalias helpers in
    UbuntuDrivers.detect (see _dmidecode_processor_modaliases and friends)."""

    #
    # _normalize_dmidecode_value()
    #

    def test_normalize_removes_spaces(self):
        """_normalize_dmidecode_value() strips all spaces"""

        self.assertEqual(
            UbuntuDrivers.detect._normalize_dmidecode_value("Intel Xeon Gold"),
            "IntelXeonGold",
        )

    def test_normalize_check_values(self):
        """_normalize_dmidecode_value() strips spaces and commas together"""

        self.assertEqual(
            UbuntuDrivers.detect._normalize_dmidecode_value(
                "ARM, Cortex A72 (Hyper:X Edition)"
            ),
            "ARMCortexA72HyperXEdition",
        )

    def test_normalize_empty_string(self):
        """_normalize_dmidecode_value() leaves an empty string empty"""

        self.assertEqual(UbuntuDrivers.detect._normalize_dmidecode_value(""), "")

    def test_normalize_noop(self):
        """_normalize_dmidecode_value() leaves a value without spaces/commas unchanged"""

        self.assertEqual(
            UbuntuDrivers.detect._normalize_dmidecode_value("AuthenticAMD"),
            "AuthenticAMD",
        )

    #
    # _get_dmidecode_string()
    #

    @patch("UbuntuDrivers.detect.subprocess.run")
    def test_get_dmidecode_string_success(self, mock_run):
        """_get_dmidecode_string() returns stdout on a zero exit code"""

        mock_run.return_value = subprocess.CompletedProcess(
            args=["dmidecode", "--string", "processor-version"],
            returncode=0,
            stdout="Cortex-A72\n",
            stderr="",
        )
        self.assertEqual(
            UbuntuDrivers.detect._get_dmidecode_string("processor-version"),
            "Cortex-A72",
        )
        # invoked dmidecode with the expected argv
        mock_run.assert_called_once()
        args, kwargs = mock_run.call_args
        self.assertEqual(args[0], ["dmidecode", "--string", "processor-version"])

    @patch("UbuntuDrivers.detect.subprocess.run")
    def test_get_dmidecode_string_strips_whitespace(self, mock_run):
        """_get_dmidecode_string() strips surrounding whitespace/newlines"""

        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="  ARM  \n\n", stderr=""
        )
        self.assertEqual(
            UbuntuDrivers.detect._get_dmidecode_string("processor-manufacturer"),
            "ARM",
        )

    @patch("UbuntuDrivers.detect.subprocess.run")
    def test_get_dmidecode_string_nonzero_returncode(self, mock_run):
        """_get_dmidecode_string() returns '' on a non-zero exit code"""

        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="ignored", stderr="permission denied"
        )
        self.assertEqual(
            UbuntuDrivers.detect._get_dmidecode_string("processor-family"), ""
        )

    @patch("UbuntuDrivers.detect.subprocess.run", side_effect=OSError("no dmidecode"))
    def test_get_dmidecode_string_missing_binary(self, mock_run):
        """_get_dmidecode_string() returns '' when dmidecode is absent (OSError)"""

        self.assertEqual(
            UbuntuDrivers.detect._get_dmidecode_string("processor-family"), ""
        )

    @patch(
        "UbuntuDrivers.detect.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd="dmidecode", timeout=10),
    )
    def test_get_dmidecode_string_timeout(self, mock_run):
        """_get_dmidecode_string() returns '' when dmidecode times out"""

        self.assertEqual(
            UbuntuDrivers.detect._get_dmidecode_string("processor-frequency"), ""
        )

    #
    # _dmidecode_processor_modaliases()
    #

    @patch("UbuntuDrivers.detect._get_dmidecode_string")
    def test_processor_modaliases_all_fields(self, mock_get):
        """_dmidecode_processor_modaliases() builds a processor:<field>:<value>
        alias per non-empty field, with values normalized"""

        values = {
            "processor-family": "ARMv8",
            "processor-manufacturer": "ARM",
            "processor-version": "Cortex A72",
            "processor-frequency": "1500 MHz",
        }
        mock_get.side_effect = lambda v: values[v]
        res = UbuntuDrivers.detect._dmidecode_processor_modaliases()
        self.assertEqual(
            res,
            {
                "dmidecode:processor:family:ARMv8": "dmidecode",
                "dmidecode:processor:manufacturer:ARM": "dmidecode",
                "dmidecode:processor:version:CortexA72": "dmidecode",
                "dmidecode:processor:frequency:1500MHz": "dmidecode",
            },
        )

    @patch("UbuntuDrivers.detect._get_dmidecode_string")
    def test_processor_modaliases_queries_expected_strings(self, mock_get):
        """_dmidecode_processor_modaliases() queries the four processor-* strings"""

        mock_get.return_value = ""
        UbuntuDrivers.detect._dmidecode_processor_modaliases()
        queried = [c.args[0] for c in mock_get.call_args_list]
        self.assertEqual(
            queried,
            [
                "processor-family",
                "processor-manufacturer",
                "processor-version",
                "processor-frequency",
            ],
        )

    @patch("UbuntuDrivers.detect._get_dmidecode_string")
    def test_processor_modaliases_skips_empty_fields(self, mock_get):
        """_dmidecode_processor_modaliases() skips fields that come back empty"""

        values = {
            "processor-family": "ARMv8",
            "processor-manufacturer": "",
            "processor-version": "Cortex A72",
            "processor-frequency": "",
        }
        mock_get.side_effect = lambda v: values[v]
        res = UbuntuDrivers.detect._dmidecode_processor_modaliases()
        self.assertEqual(
            res,
            {
                "dmidecode:processor:family:ARMv8": "dmidecode",
                "dmidecode:processor:version:CortexA72": "dmidecode",
            },
        )

    @patch("UbuntuDrivers.detect._get_dmidecode_string", return_value="")
    def test_processor_modaliases_all_empty(self, mock_get):
        """_dmidecode_processor_modaliases() returns {} when nothing is available"""

        self.assertEqual(UbuntuDrivers.detect._dmidecode_processor_modaliases(), {})

    #
    # dmidecode_aliases() / system_modaliases() integration
    #

    @patch("UbuntuDrivers.detect._dmidecode_processor_modaliases")
    def test_dmidecode_aliases_returns_processor_aliases(self, mock_proc):
        """dmidecode_aliases() returns the dmidecode processor aliases"""

        mock_proc.return_value = {"dmidecode:processor:manufacturer:ARM": "dmidecode"}
        res = UbuntuDrivers.detect.dmidecode_aliases()
        self.assertEqual(res, {"dmidecode:processor:manufacturer:ARM": "dmidecode"})

    @patch("UbuntuDrivers.detect._dmidecode_processor_modaliases")
    def test_system_modaliases_excludes_processor_aliases(self, mock_proc):
        """system_modaliases() no longer merges the dmidecode processor aliases;
        those are provided separately via dmidecode_aliases()"""

        mock_proc.return_value = {"dmidecode:processor:manufacturer:ARM": "dmidecode"}
        umockdev = gen_fakehw()
        res = UbuntuDrivers.detect.system_modaliases(umockdev.get_sys_dir())
        # dmidecode aliases are not merged into the sysfs-derived ones
        self.assertNotIn("dmidecode:processor:manufacturer:ARM", res)
        # regular sysfs modaliases are still present
        self.assertIn("pci:vDEADBEEFd00", res)


class ToolTest(unittest.TestCase):
    """Test ubuntu-drivers tool"""

    maxDiff = None

    @staticmethod
    def _filter_root_warning(err):
        """Drop the informational non-root warning that 'ubuntu-drivers list'
        emits when not run as root, so tests can assert on real errors only."""
        return "\n".join(
            line for line in err.splitlines() if "is not being run as root" not in line
        )

    @classmethod
    def setUpClass(klass):
        klass.archive = gen_fakearchive()
        klass.archive.create_deb("noalias")
        klass.archive.create_deb(
            "bcmwl-kernel-source",
            extra_tags={
                "Modaliases": "wl(usb:v9876dABCDsv*sd*bc00sc*i*, pci:v0000BEEFd*sv*sd*bc*sc*i00)"
            },
        )

        # set up a test chroot
        klass.chroot = aptdaemon.test.Chroot()
        klass.chroot.setup()
        klass.chroot.add_test_repository()
        klass.chroot.add_repository(klass.archive.path, True, False)
        klass.chroot_apt_conf = os.path.join(klass.chroot.path, "aptconfig")
        with open(klass.chroot_apt_conf, "w") as f:
            f.write(
                """Dir "%(root)s";
Dir::State::status "%(root)s/var/lib/dpkg/status";
Debug::NoLocking "true";
DPKG::options:: "--root=%(root)s --log=%(root)s/var/log/dpkg.log";
APT::Get::AllowUnauthenticated "true";
"""
                % {"root": klass.chroot.path}
            )
        os.environ["APT_CONFIG"] = klass.chroot_apt_conf

        klass.tool_path = os.path.join(ROOT_DIR, "ubuntu-drivers")

        # no custom detection plugins by default
        klass.plugin_dir = os.path.join(klass.chroot.path, "detect")
        os.environ["UBUNTU_DRIVERS_DETECT_DIR"] = klass.plugin_dir
        os.environ["PYTHONPATH"] = ROOT_DIR

        # avoid failures due to unexpected udevadm debug messages if kernel is
        # booted with "debug"
        os.environ["SYSTEMD_LOG_LEVEL"] = "warning"

    @classmethod
    def tearDownClass(klass):
        klass.chroot.remove()

    def setUp(self):
        """Create a fake sysfs"""

        self.umockdev = gen_fakehw()
        os.environ["UBUNTU_DRIVERS_SYS_DIR"] = self.umockdev.get_sys_dir()

    def tearDown(self):
        # some tests install this package
        apt = subprocess.Popen(
            ["apt-get", "purge", "-y", "bcmwl-kernel-source"], stdout=subprocess.PIPE
        )
        apt.communicate()
        self.assertEqual(apt.returncode, 0)

    def test_list_chroot(self):
        """ubuntu-drivers list for fake sysfs and chroot"""

        ud = subprocess.Popen(
            [self.tool_path, "list"],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, err = ud.communicate()
        self.assertEqual(self._filter_root_warning(err), "")
        self.assertEqual(
            set(out.splitlines()),
            set(
                [
                    "vanilla",
                    "chocolate",
                    "bcmwl-kernel-source",
                    "nvidia-driver-xxx",
                    "stracciatella",
                    "tuttifrutti",
                    "neapolitan",
                ]
            ),
        )
        self.assertEqual(ud.returncode, 0)

    def test_list_recommended_chroot(self):
        """ubuntu-drivers list --recommended collapses the nvidia variants"""

        # Add more nvidia alternatives for the fake nvidia card, so that the
        # variant group holds more than one candidate. nvidia-driver-470 is
        # the best candidate of the group, and thus the recommended one.
        debs = []
        for package in ("nvidia-driver-390", "nvidia-driver-470"):
            debs.append(
                self.archive.create_deb(
                    package,
                    dependencies={"Depends": "xorg-video-abi-4"},
                    extra_tags={
                        "Modaliases": (
                            "nv(pci:v000010DEd000010C3sv*sd*bc03sc*i*,"
                            " pci:v000010DEd000010C4sv*sd*bc03sc*i*,)"
                        )
                    },
                )
            )
        self.chroot.add_repository(self.archive.path, True, False)

        def drop_nvidia_alternatives():
            for deb in debs:
                os.unlink(deb)
            self.archive.update_index()
            self.chroot.add_repository(self.archive.path, True, False)

        self.addCleanup(drop_nvidia_alternatives)

        # a plain list shows every applicable driver
        ud = subprocess.Popen(
            [self.tool_path, "list"],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, err = ud.communicate()
        self.assertEqual(self._filter_root_warning(err), "")
        self.assertEqual(ud.returncode, 0)
        self.assertEqual(
            set(out.splitlines()),
            set(
                [
                    "vanilla",
                    "chocolate",
                    "bcmwl-kernel-source",
                    "nvidia-driver-xxx",
                    "nvidia-driver-390",
                    "nvidia-driver-470",
                    "stracciatella",
                    "tuttifrutti",
                    "neapolitan",
                ]
            ),
        )

        # --recommended only keeps the recommended driver of the variant
        # group, while every other suggested package is still listed
        ud = subprocess.Popen(
            [self.tool_path, "list", "--recommended"],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, err = ud.communicate()
        self.assertEqual(self._filter_root_warning(err), "")
        self.assertEqual(ud.returncode, 0)
        self.assertEqual(
            set(out.splitlines()),
            set(
                [
                    "vanilla",
                    "chocolate",
                    "bcmwl-kernel-source",
                    "nvidia-driver-470",
                    "stracciatella",
                    "tuttifrutti",
                    "neapolitan",
                ]
            ),
        )

    def test_list_oem_chroot(self):
        """ubuntu-drivers list-oem for fake sysfs and chroot"""
        listfile = os.path.join(self.chroot.path, "pkgs")
        self.addCleanup(os.unlink, listfile)

        # Add an oem metapackage
        oem_deb = self.archive.create_deb(
            "oem-pistacchio-meta",
            extra_tags={
                "Modaliases": "meta(dmi:*pnXPS137390:*, pci:*sv00001028sd00000962*)"
            },
        )
        self.archive.create_deb(
            "oem-wasabi-meta",
            extra_tags={"Midr": "implementer:0x4e,part_number:0x010"},
        )
        self.archive.create_deb(
            "oem-nonmatching-meta",
            extra_tags={"Midr": "implementer:0x41,part_number:0xd4f"},
        )

        identification_dir = os.path.join(
            self.umockdev.get_sys_dir(),
            "devices",
            "system",
            "cpu",
            "cpu0",
            "regs",
            "identification",
        )
        os.makedirs(identification_dir)
        with open(os.path.join(identification_dir, "midr_el1"), "w") as midr_file:
            midr_file.write("0x000000004e0f0100\n")

        self.chroot.add_repository(self.archive.path, True, False)

        def drop_oem_metapackage():
            os.unlink(oem_deb)
            self.archive.update_index()
            self.chroot.add_repository(self.archive.path, True, False)

        self.addCleanup(drop_oem_metapackage)

        ud = subprocess.Popen(
            [self.tool_path, "list-oem", "--package-list", listfile],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, err = ud.communicate()
        self.assertEqual(self._filter_root_warning(err), "")
        expected_packages = {"oem-pistacchio-meta", "oem-wasabi-meta"}
        self.assertEqual(set(out.splitlines()), expected_packages)
        self.assertEqual(ud.returncode, 0)

        with open(listfile) as f:
            self.assertEqual(set(f.read().splitlines()), expected_packages)

    def test_list_detect_plugins(self):
        """ubuntu-drivers list includes custom detection plugins"""

        os.mkdir(self.plugin_dir)
        self.addCleanup(shutil.rmtree, self.plugin_dir)

        with open(os.path.join(self.plugin_dir, "special.py"), "w") as f:
            f.write(
                'def detect(apt): return ["special", "special-uninst", "special-unavail", "picky"]\n'
            )

        ud = subprocess.Popen(
            [self.tool_path, "list"],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, err = ud.communicate()
        self.assertEqual(self._filter_root_warning(err), "")
        self.assertEqual(
            set(out.splitlines()),
            set(
                [
                    "vanilla",
                    "chocolate",
                    "bcmwl-kernel-source",
                    "nvidia-driver-xxx",
                    "special",
                    "picky",
                    "stracciatella",
                    "tuttifrutti",
                    "neapolitan",
                ]
            ),
        )
        self.assertEqual(ud.returncode, 0)

    def test_devices_chroot(self):
        """ubuntu-drivers devices for fake sysfs and chroot"""

        ud = subprocess.Popen(
            [self.tool_path, "devices"],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, err = ud.communicate()
        self.assertEqual(err, "")
        self.assertTrue("/devices/white ==" in out)
        self.assertTrue("modalias : pci:v00001234d00sv00000001sd00bc00sc00i00" in out)
        self.assertTrue("driver   : vanilla - third-party free" in out)
        self.assertTrue("/devices/black ==" in out)
        self.assertTrue("/devices/graphics ==" in out)
        self.assertTrue("xserver-xorg-video-nouveau - distro free builtin" in out)
        self.assertTrue("nvidia-driver-xxx - third-party non-free recommended" in out)
        self.assertEqual(ud.returncode, 0)

    def test_devices_detect_plugins(self):
        """ubuntu-drivers devices includes custom detection plugins"""

        os.mkdir(self.plugin_dir)
        self.addCleanup(shutil.rmtree, self.plugin_dir)

        with open(os.path.join(self.plugin_dir, "special.py"), "w") as f:
            f.write(
                'def detect(apt): return ["special", "special-uninst", "special-unavail", "picky"]\n'
            )

        ud = subprocess.Popen(
            [self.tool_path, "devices"],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, err = ud.communicate()
        self.assertEqual(err, "")

        # only look at the part after special.py
        special_off = out.find("== special.py ==")
        self.assertGreaterEqual(special_off, 0, out)
        out = out[special_off:]
        self.assertTrue("picky - third-party free" in out, out)
        self.assertTrue("special - third-party free" in out, out)
        self.assertEqual(ud.returncode, 0)

    def test_auto_install_chroot(self):
        """ubuntu-drivers install for fake sysfs and chroot"""

        ud = subprocess.Popen(
            ["python3", "-m", "tests.patchos", self.tool_path, "install"],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=os.environ,
        )
        out, err = ud.communicate()
        # self.assertEqual(err, '')
        self.assertTrue("bcmwl-kernel-source" in out, out)
        self.assertFalse("vanilla" in out, out)
        self.assertFalse("noalias" in out, out)
        self.assertEqual(ud.returncode, 0)

        # now all packages should be installed, so it should not do anything
        ud = subprocess.Popen(
            ["python3", "-m", "tests.patchos", self.tool_path, "install"],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=os.environ,
        )
        out, err = ud.communicate()
        # self.assertEqual(err, '')
        self.assertFalse("bcmwl-kernel-source" in out, out)
        self.assertEqual(ud.returncode, 0)

    def test_auto_install_chroot_no_root_access(self):
        """ubuntu-drivers install for fake sysfs and chroot, but no root privileges"""

        ud = subprocess.Popen(
            [self.tool_path, "install"],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=os.environ,
        )
        out, err = ud.communicate()
        # self.assertEqual(err, '')
        self.assertFalse("bcmwl-kernel-source" in out, out)
        self.assertEqual(ud.returncode, 1)

        # now all packages should be installed, so it should not do anything

    def test_auto_install_packagelist(self):
        """ubuntu-drivers install package list creation"""

        listfile = os.path.join(self.chroot.path, "pkgs")
        self.addCleanup(os.unlink, listfile)

        ud = subprocess.Popen(
            [
                "python3",
                "-m",
                "tests.patchos",
                self.tool_path,
                "install",
                "--package-list",
                listfile,
            ],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, err = ud.communicate()
        # self.assertEqual(err, '')
        self.assertEqual(ud.returncode, 0)

        with open(listfile) as f:
            self.assertEqual(f.read(), "bcmwl-kernel-source\n")

    def test_debug(self):
        """ubuntu-drivers debug"""

        os.mkdir(self.plugin_dir)
        self.addCleanup(shutil.rmtree, self.plugin_dir)

        with open(os.path.join(self.plugin_dir, "special.py"), "w") as f:
            f.write(
                'def detect(apt): return ["special", "special-uninst", "special-unavail"]\n'
            )

        ud = subprocess.Popen(
            [self.tool_path, "debug"],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, err = ud.communicate()
        self.assertEqual(err, "", err)
        self.assertEqual(ud.returncode, 0)
        # shows messages from detection/plugins
        self.assertTrue("special-uninst is incompatible" in out, out)
        self.assertTrue("unavailable package special-unavail" in out, out)
        # shows modaliases
        self.assertTrue(modalias_nv in out, out)
        # driver packages
        self.assertTrue(
            "available: 1 (auto-install)  [third party]  free  modalias:" in out, out
        )

    def test_welcome_page_with_subcommand(self):
        """ubuntu-drivers does not show welcome page when subcommand is provided"""

        # Test that running ubuntu-drivers with a subcommand does not show welcome page
        ud = subprocess.Popen(
            [self.tool_path, "list"],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, err = ud.communicate()
        self.assertEqual(self._filter_root_warning(err), "")
        self.assertNotIn("=== Welcome to ubuntu-drivers ===", out)
        self.assertNotIn("This tool helps you install and manage hardware drivers", out)
        self.assertNotIn("--- Installed OEM / NVIDIA Drivers ---", out)
        self.assertEqual(ud.returncode, 0)


class PluginsTest(unittest.TestCase):
    """Test detect-plugins/*"""

    def test_plugin_errors(self):
        """shipped plugins work without errors or crashes"""

        env = os.environ.copy()
        env["UBUNTU_DRIVERS_DETECT_DIR"] = os.path.join(ROOT_DIR, "detect-plugins")

        ud = subprocess.Popen(
            [os.path.join(ROOT_DIR, "ubuntu-drivers"), "debug"],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        out, err = ud.communicate()
        self.assertEqual(err, "")
        # real system packages should not match our fake modalises
        self.assertFalse("ERROR" in out, out)
        self.assertFalse("Traceback" in out, out)
        self.assertEqual(ud.returncode, 0)


class KernelDectionTest(unittest.TestCase):
    """Test UbuntuDrivers.kerneldetection"""

    def setUp(self):
        """Create a fake sysfs"""

        self.umockdev = gen_fakehw()

        # no custom detection plugins by default
        self.plugin_dir = tempfile.mkdtemp()
        os.environ["UBUNTU_DRIVERS_DETECT_DIR"] = self.plugin_dir
        os.environ["UBUNTU_DRIVERS_SYS_DIR"] = self.umockdev.get_sys_dir()

    def tearDown(self):
        shutil.rmtree(self.plugin_dir)

    def test_linux_headers_detection_chroot(self):
        """get_linux_headers_metapackage() for test package repository"""
        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()

            # Image packages
            archive.create_deb(
                "linux-image-4.15.0-20-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )
            archive.create_deb(
                "linux-image-5.0.0-27-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed-hwe"},
            )
            archive.create_deb(
                "linux-image-5.0.0-20-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed-hwe-edge"},
            )

            # Image metapackages
            archive.create_deb(
                "linux-image-generic",
                dependencies={"Depends": "linux-image-4.15.0-20-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-5.0.0-27-generic"},
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-5.0.0-20-generic"},
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )
            # Header packages
            archive.create_deb(
                "linux-headers-4.15.0-20-generic", extra_tags={"Source": "linux"}
            )
            archive.create_deb(
                "linux-headers-5.0.0-27-generic",
                extra_tags={"Source": "linux-signed-hwe"},
            )
            archive.create_deb(
                "linux-headers-5.0.0-20-generic",
                extra_tags={"Source": "linux-signed-hwe-edge"},
            )

            # Header metapackages
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-5.0.0-27-generic"},
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-headers-generic",
                dependencies={"Depends": "linux-headers-4.15.0-20-generic"},
                extra_tags={"Source": "linux-signed"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-5.0.0-20-generic"},
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )

            # Full metas
            archive.create_deb(
                "linux-generic",
                dependencies={
                    "Depends": "linux-image-generic, " "linux-headers-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-18.04, "
                    "linux-headers-generic-hwe-18.04"
                },
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={
                    "Depends": "linux-image-generic-hwe-18.04-edge, "
                    "linux-headers-generic-hwe-18.04-edge"
                },
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )

            chroot.add_repository(archive.path, True, False)

            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_headers_metapackage()
            self.assertEqual(linux, "")

            # Install kernel packages
            for pkg in (
                "linux-image-4.15.0-20-generic",
                "linux-image-5.0.0-27-generic",
                "linux-image-5.0.0-20-generic",
                "linux-headers-4.15.0-20-generic",
                "linux-headers-5.0.0-27-generic",
                "linux-headers-5.0.0-20-generic",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic",
                "linux-image-generic-hwe-18.04-edge",
                "linux-generic-hwe-18.04",
                "linux-generic",
                "linux-generic-hwe-18.04-edge",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_headers_metapackage()
            self.assertEqual(linux, "linux-headers-generic-hwe-18.04")
        finally:
            chroot.remove()

    def test_linux_headers_detection_names_chroot2(self):
        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            archive.create_deb(
                "linux-image-powerpc-smp",
                dependencies={"Depends": "linux-image-3.8.0-1-powerpc-smp"},
                extra_tags={"Source": "linux-ppc"},
            )

            archive.create_deb(
                "linux-image-powerpc-e500",
                dependencies={"Depends": "linux-image-3.8.0-3-powerpc-e500"},
                extra_tags={"Source": "linux-ppc"},
            )

            archive.create_deb(
                "linux-image-powerpc64-smp",
                dependencies={"Depends": "linux-image-3.8.0-2-powerpc64-smp"},
                extra_tags={"Source": "linux-ppc"},
            )

            archive.create_deb(
                "linux-headers-powerpc-smp",
                dependencies={"Depends": "linux-headers-3.8.0-1-powerpc-smp"},
                extra_tags={"Source": "linux-ppc"},
            )

            archive.create_deb(
                "linux-headers-powerpc-e500",
                dependencies={"Depends": "linux-headers-3.8.0-3-powerpc-e500"},
                extra_tags={"Source": "linux-ppc"},
            )

            archive.create_deb(
                "linux-headers-powerpc64-smp",
                dependencies={"Depends": "linux-headers-3.8.0-2-powerpc64-smp"},
                extra_tags={"Source": "linux-ppc"},
            )

            archive.create_deb(
                "linux-powerpc-smp",
                dependencies={
                    "Depends": "linux-headers-3.8.0-1-powerpc-smp, "
                    "linux-image-3.8.0-1-powerpc-smp"
                },
                extra_tags={"Source": "linux-ppc"},
            )

            archive.create_deb(
                "linux-powerpc-e500",
                dependencies={
                    "Depends": "linux-headers-3.8.0-3-powerpc-e500, "
                    "linux-image-3.8.0-3-powerpc-e500"
                },
                extra_tags={"Source": "linux-ppc"},
            )

            archive.create_deb(
                "linux-powerpc64-smp",
                dependencies={
                    "Depends": "linux-headers-3.8.0-2-powerpc64-smp, "
                    "linux-image-3.8.0-2-powerpc64-smp"
                },
                extra_tags={"Source": "linux-ppc"},
            )

            archive.create_deb(
                "linux-image-3.8.0-3-powerpc-e500",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-ppc"},
            )
            archive.create_deb(
                "linux-image-3.8.0-1-powerpc-smp",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-ppc"},
            )
            archive.create_deb(
                "linux-image-3.5.0-19-powerpc64-smp",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-ppc"},
            )
            archive.create_deb(
                "linux-image-3.8.0-2-powerpc64-smp",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-ppc"},
            )

            archive.create_deb(
                "linux-headers-3.8.0-3-powerpc-e500", extra_tags={"Source": "linux-ppc"}
            )
            archive.create_deb(
                "linux-headers-3.8.0-1-powerpc-smp", extra_tags={"Source": "linux-ppc"}
            )
            archive.create_deb(
                "linux-headers-3.5.0-19-powerpc64-smp",
                extra_tags={"Source": "linux-ppc"},
            )
            archive.create_deb(
                "linux-headers-3.8.0-2-powerpc64-smp",
                extra_tags={"Source": "linux-ppc"},
            )

            chroot.add_repository(archive.path, True, False)

            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux_headers = kernel_detection.get_linux_headers_metapackage()
            self.assertEqual(linux_headers, "")

            # Install kernel packages
            for pkg in (
                "linux-image-powerpc-smp",
                "linux-headers-powerpc-smp",
                "linux-powerpc-smp",
                "linux-image-powerpc-e500",
                "linux-headers-powerpc-e500",
                "linux-powerpc-e500",
                "linux-image-powerpc64-smp",
                "linux-headers-powerpc64-smp",
                "linux-powerpc64-smp",
                "linux-image-3.8.0-3-powerpc-e500",
                "linux-image-3.8.0-1-powerpc-smp",
                "linux-image-3.5.0-19-powerpc64-smp",
                "linux-image-3.8.0-2-powerpc64-smp",
                "linux-headers-3.8.0-3-powerpc-e500",
                "linux-headers-3.8.0-1-powerpc-smp",
                "linux-headers-3.5.0-19-powerpc64-smp",
                "linux-headers-3.8.0-2-powerpc64-smp",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux_headers = kernel_detection.get_linux_headers_metapackage()
            self.assertEqual(linux_headers, "linux-headers-powerpc-e500")
        finally:
            chroot.remove()

    def test_linux_headers_detection_names_chroot3(self):
        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()

            archive.create_deb(
                "linux-image-3.5.0-19-lowlatency",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-lowlatency"},
            )
            archive.create_deb(
                "linux-image-3.5.0-19-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-image-3.8.0-0-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-lts-quantal"},
            )
            archive.create_deb(
                "linux-headers-3.5.0-19-lowlatency",
                extra_tags={"Source": "linux-lowlatency"},
            )
            archive.create_deb(
                "linux-headers-3.5.0-19-generic", extra_tags={"Source": "linux-meta"}
            )
            archive.create_deb(
                "linux-headers-3.8.0-0-generic",
                extra_tags={"Source": "linux-lts-quantal"},
            )
            archive.create_deb(
                "linux-headers-generic",
                dependencies={"Depends": "linux-headers-3.5.0-19-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-image-generic",
                dependencies={"Depends": "linux-image-3.5.0-19-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic",
                dependencies={
                    "Depends": "linux-image-generic, " "linux-headers-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-lowlatency",
                dependencies={"Depends": "linux-headers-3.5.0-19-lowlatency"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-image-lowlatency",
                dependencies={"Depends": "linux-image-3.5.0-19-lowlatency"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-lowlatency",
                dependencies={
                    "Depends": "linux-image-lowlatency, " "linux-headers-lowlatency"
                },
                extra_tags={"Source": "linux-lowlatency"},
            )
            archive.create_deb(
                "linux-headers-generic-lts-quantal",
                dependencies={"Depends": "linux-headers-3.8.0-0-generic"},
                extra_tags={"Source": "linux-meta-lts-quantal"},
            )
            archive.create_deb(
                "linux-image-generic-lts-quantal",
                dependencies={"Depends": "linux-image-3.8.0-0-generic"},
                extra_tags={"Source": "linux-meta-lts-quantal"},
            )
            archive.create_deb(
                "linux-generic-lts-quantal",
                dependencies={
                    "Depends": "linux-image-generic-lts-quantal, "
                    "linux-headers-generic-lts-quantal"
                },
                extra_tags={"Source": "linux-meta-lts-quantal"},
            )

            chroot.add_repository(archive.path, True, False)

            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux_headers = kernel_detection.get_linux_headers_metapackage()
            self.assertEqual(linux_headers, "")

            # Install kernel packages
            for pkg in (
                "linux-image-3.5.0-19-lowlatency",
                "linux-image-3.5.0-19-generic",
                "linux-image-3.8.0-0-generic",
                "linux-headers-3.5.0-19-lowlatency",
                "linux-headers-3.5.0-19-generic",
                "linux-headers-3.8.0-0-generic",
                "linux-image-lowlatency",
                "linux-image-generic",
                "linux-image-generic-lts-quantal",
                "linux-headers-lowlatency",
                "linux-headers-generic",
                "linux-headers-generic-lts-quantal",
                "linux-lowlatency",
                "linux-generic",
                "linux-generic-lts-quantal",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux_headers = kernel_detection.get_linux_headers_metapackage()
            self.assertEqual(linux_headers, "linux-headers-generic-lts-quantal")
        finally:
            chroot.remove()

    def test_linux_headers_detection_names_chroot4(self):
        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()

            # Images
            archive.create_deb(
                "linux-image-5.0.0-27-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed-hwe"},
            )
            archive.create_deb(
                "linux-image-4.15.0-62-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )
            archive.create_deb(
                "linux-image-5.0.0-20-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed-hwe-edge"},
            )
            # Headers
            archive.create_deb(
                "linux-headers-5.0.0-27-generic",
                extra_tags={"Source": "linux-signed-hwe"},
            )
            archive.create_deb(
                "linux-headers-4.15.0-62-generic", extra_tags={"Source": "linux-signed"}
            )
            archive.create_deb(
                "linux-headers-5.0.0-20-generic",
                extra_tags={"Source": "linux-signed-hwe-edge"},
            )
            # Image meta
            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-5.0.0-27-generic"},
                extra_tags={"Source": "linux-meta-hwe"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-5.0.0-20-generic"},
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={"Depends": "linux-image-4.15.0-62-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            # Header meta
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-5.0.0-27-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-5.0.0-20-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-headers-generic",
                dependencies={"Depends": "linux-headers-4.15.0-62-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            # Meta
            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-18.04, "
                    "linux-headers-generic-hwe-18.04"
                },
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={
                    "Depends": "linux-image-generic-hwe-18.04-edge, "
                    "linux-headers-generic-hwe-18.04-edge"
                },
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )
            archive.create_deb(
                "linux-generic",
                dependencies={
                    "Depends": "linux-image-generic, " "linux-headers-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            chroot.add_repository(archive.path, True, False)

            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "")

            # Install kernel packages:
            #   Only one kernel will be installed
            #   With some (more recent headers still installed)
            for pkg in (
                "linux-image-4.15.0-62-generic",
                "linux-headers-4.15.0-62-generic",
                "linux-headers-5.0.0-27-generic",
                "linux-headers-5.0.0-20-generic",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-image-generic",
                "linux-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "linux-generic")
            linux_image = kernel_detection.get_linux_image_metapackage()
            self.assertEqual(linux_image, "linux-image-generic")
            linux_headers = kernel_detection.get_linux_headers_metapackage()
            self.assertEqual(linux_headers, "linux-headers-generic")

        finally:
            chroot.remove()

    def test_linux_detection_chroot(self):
        """get_linux_metapackage() for test package repository"""
        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()

            # Image packages
            archive.create_deb(
                "linux-image-4.15.0-20-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )
            archive.create_deb(
                "linux-image-5.0.0-27-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed-hwe"},
            )
            archive.create_deb(
                "linux-image-5.0.0-20-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed-hwe-edge"},
            )
            # Image metapackages
            archive.create_deb(
                "linux-image-generic",
                dependencies={"Depends": "linux-image-4.15.0-20-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-5.0.0-27-generic"},
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-5.0.0-20-generic"},
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )
            # Header packages
            archive.create_deb(
                "linux-headers-4.15.0-20-generic", extra_tags={"Source": "linux"}
            )
            archive.create_deb(
                "linux-headers-5.0.0-27-generic",
                extra_tags={"Source": "linux-signed-hwe"},
            )
            archive.create_deb(
                "linux-headers-5.0.0-20-generic",
                extra_tags={"Source": "linux-signed-hwe-edge"},
            )
            # Header metapackages
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-5.0.0-27-generic"},
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-headers-generic",
                dependencies={"Depends": "linux-headers-4.15.0-20-generic"},
                extra_tags={"Source": "linux-signed"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-5.0.0-20-generic"},
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )
            # Full metas
            archive.create_deb(
                "linux-generic",
                dependencies={
                    "Depends": "linux-image-generic, " "linux-headers-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-18.04, "
                    "linux-headers-generic-hwe-18.04"
                },
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={
                    "Depends": "linux-image-generic-hwe-18.04-edge, "
                    "linux-headers-generic-hwe-18.04-edge"
                },
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )

            chroot.add_repository(archive.path, True, False)

            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "")

            # Install kernel packages
            for pkg in (
                "linux-image-4.15.0-20-generic",
                "linux-image-5.0.0-27-generic",
                "linux-image-5.0.0-20-generic",
                "linux-headers-4.15.0-20-generic",
                "linux-headers-5.0.0-27-generic",
                "linux-headers-5.0.0-20-generic",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic",
                "linux-image-generic-hwe-18.04-edge",
                "linux-generic-hwe-18.04",
                "linux-generic",
                "linux-generic-hwe-18.04-edge",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "linux-generic-hwe-18.04")
        finally:
            chroot.remove()

    def test_linux_detection_names_chroot2(self):
        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            archive.create_deb(
                "linux-image-powerpc-smp", extra_tags={"Source": "linux-ppc"}
            )
            archive.create_deb(
                "linux-image-powerpc-e500",
                dependencies={"Depends": "linux-image-3.8.0-3-powerpc-e500"},
                extra_tags={"Source": "linux-ppc"},
            )
            archive.create_deb(
                "linux-powerpc-e500",
                dependencies={"Depends": "linux-image-powerpc-e500"},
                extra_tags={"Source": "linux-ppc"},
            )
            archive.create_deb(
                "linux-image-3.8.0-3-powerpc-e500",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-ppc"},
            )
            archive.create_deb(
                "linux-image-3.8.0-1-powerpc-smp",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-ppc"},
            )
            archive.create_deb(
                "linux-image-3.5.0-19-powerpc64-smp",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-ppc"},
            )
            archive.create_deb(
                "linux-image-3.8.0-2-powerpc64-smp",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-ppc"},
            )
            archive.create_deb(
                "linux-image-3.0.27-1-ac100",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-ac100"},
            )

            chroot.add_repository(archive.path, True, False)

            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "")

            # Install kernel packages
            for pkg in (
                "linux-image-powerpc-smp",
                "linux-image-powerpc-e500",
                "linux-powerpc-e500",
                "linux-image-3.8.0-3-powerpc-e500",
                "linux-image-3.8.0-1-powerpc-smp",
                "linux-image-3.5.0-19-powerpc64-smp",
                "linux-image-3.8.0-2-powerpc64-smp",
                "linux-image-3.0.27-1-ac100",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "linux-powerpc-e500")
        finally:
            chroot.remove()

    def test_linux_detection_names_chroot5(self):
        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            archive.create_deb(
                "linux-lowlatency",
                dependencies={"Depends": "linux-image-lowlatency"},
                extra_tags={"Source": "linux-lowlatency"},
            )
            archive.create_deb(
                "linux-image-lowlatency",
                dependencies={"Depends": "linux-image-3.8.0-0-lowlatency"},
                extra_tags={"Source": "linux-lowlatency"},
            )

            archive.create_deb(
                "linux-image-3.2.0-36-lowlatency-pae",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-lowlatency"},
            )
            archive.create_deb(
                "linux-image-3.8.0-0-lowlatency",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-lowlatency"},
            )
            archive.create_deb(
                "linux-image-3.5.0-18-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-lts-quantal"},
            )
            archive.create_deb(
                "linux-image-3.5.0-19-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-lts-quantal"},
            )
            archive.create_deb(
                "linux-image-generic", extra_tags={"Source": "linux-meta"}
            )
            archive.create_deb(
                "linux-image-generic-lts-quantal",
                extra_tags={"Source": "linux-meta-lts-quantal"},
            )
            chroot.add_repository(archive.path, True, False)

            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "")

            # Install kernel packages
            for pkg in (
                "linux-image-3.2.0-36-lowlatency-pae",
                "linux-image-3.8.0-0-lowlatency",
                "linux-image-3.5.0-18-generic",
                "linux-image-3.5.0-19-generic",
                "linux-image-generic",
                "linux-image-generic-lts-quantal",
                "linux-image-lowlatency",
                "linux-lowlatency",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "linux-lowlatency")
        finally:
            chroot.remove()

    def test_linux_detection_names_chroot6(self):
        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            archive.create_deb(
                "linux-image-5.0.0-27-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed-hwe"},
            )
            archive.create_deb(
                "linux-image-4.15.0-62-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )
            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-5.0.0-27-generic"},
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-image-5.0.0-20-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed-hwe-edge"},
            )
            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-5.0.0-20-generic"},
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-18.04, "
                    "linux-headers-generic-hwe-18.04"
                },
                extra_tags={"Source": "linux-meta-hwe"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={
                    "Depends": "linux-image-generic-hwe-18.04-edge, "
                    "linux-headers-generic-hwe-18.04-edge"
                },
                extra_tags={"Source": "linux-meta-hwe-edge"},
            )
            archive.create_deb("linux-headers-generic-hwe-18.04", extra_tags={})
            archive.create_deb("linux-headers-generic-hwe-18.04-edge", extra_tags={})
            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-4.15.0-62-generic, "
                    "linux-headers-4.15.0-62-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-image-generic-lts-quantal",
                extra_tags={"Source": "linux-meta-lts-quantal"},
            )
            chroot.add_repository(archive.path, True, False)

            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "")

            # Install kernel packages
            for pkg in (
                "linux-image-5.0.0-27-generic",
                "linux-image-5.0.0-20-generic",
                "linux-image-4.15.0-62-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-image-generic",
                "linux-image-generic-lts-quantal",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "linux-generic-hwe-18.04")
        finally:
            chroot.remove()

    def test_linux_detection_names_chroot7(self):
        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)

            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "")

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "linux-generic-hwe-20.04")
        finally:
            chroot.remove()

    def test_linux_detection_names_chroot8(self):
        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()
            archive.create_deb(
                "linux-image-5.4.0-25-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.3.0-29-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.4.0-24-generic",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed"},
            )

            archive.create_deb(
                "linux-image-5.6.0-1007-oem",
                dependencies={"Provides": "linux-image"},
                extra_tags={"Source": "linux-signed-oem-5.6"},
            )

            archive.create_deb(
                "linux-headers-5.4.0-24-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.4.0-25-generic", extra_tags={"Source": "linux-signed"}
            )

            archive.create_deb(
                "linux-headers-5.6.0-1007-oem", extra_tags={"Source": "linux-oem-5.6"}
            )

            archive.create_deb(
                "linux-image-generic",
                dependencies={
                    "Depends": "linux-image-5.4.0-25-generic, "
                    "linux-headers-5.4.0-25-generic"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-image-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-image-generic-hwe-20.04",
                dependencies={"Depends": "linux-image-5.4.0-25-generic"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-generic-hwe-20.04",
                dependencies={
                    "Depends": "linux-image-generic-hwe-20.04, "
                    "linux-headers-generic-hwe-20.04"
                },
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-oem-20.04",
                dependencies={
                    "Depends": "linux-image-oem-20.04, " "linux-headers-oem-20.04"
                },
                extra_tags={"Source": "linux-meta-oem-5.6"},
            )

            archive.create_deb(
                "linux-image-oem-20.04",
                dependencies={"Depends": "linux-image-5.6.0-1007-oem"},
                extra_tags={"Source": "linux-meta"},
            )

            archive.create_deb(
                "linux-headers-oem-20.04",
                dependencies={"Depends": "linux-headers-5.6.0-1007-oem"},
                extra_tags={"Source": "linux-meta-oem-5.6"},
            )

            archive.create_deb(
                "linux-headers-generic-hwe-20.04",
                dependencies={"Depends": "linux-headers-5.4.0-25-generic"},
                extra_tags={},
            )

            archive.create_deb(
                "linux-generic-hwe-18.04",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-generic"},
                extra_tags={"Source": "linux-meta"},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )
            archive.create_deb(
                "linux-headers-generic-hwe-18.04-edge",
                dependencies={"Depends": "linux-headers-generic"},
                extra_tags={},
            )

            chroot.add_repository(archive.path, True, False)

            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "")

            # Install kernel packages
            for pkg in (
                "linux-image-5.4.0-25-generic",
                "linux-image-5.4.0-24-generic",
                "linux-image-5.3.0-29-generic",
                "linux-image-5.6.0-1007-oem",
                "linux-headers-5.4.0-24-generic",
                "linux-headers-5.4.0-25-generic",
                "linux-headers-5.6.0-1007-oem",
                "linux-image-generic-hwe-18.04",
                "linux-image-generic-hwe-18.04-edge",
                "linux-image-generic-hwe-20.04",
                "linux-image-oem-20.04",
                "linux-headers-generic-hwe-18.04",
                "linux-headers-generic-hwe-18.04-edge",
                "linux-headers-generic-hwe-20.04",
                "linux-headers-oem-20.04",
                "linux-generic-hwe-18.04",
                "linux-generic-hwe-18.04-edge",
                "linux-generic-hwe-20.04",
                "linux-oem-20.04",
                "linux-image-generic",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)
            linux = kernel_detection.get_linux_metapackage()
            self.assertEqual(linux, "linux-oem-20.04")
        finally:
            chroot.remove()

    def test_linux_detection_fips_hmac_chroot(self):
        """FIPS linux-image-hmac-* packages are not kernel images"""
        chroot = aptdaemon.test.Chroot()
        try:
            chroot.setup()
            chroot.add_test_repository()
            archive = gen_fakearchive()

            # Images, their HMAC files and headers
            for abi in ("5.15.0-163-fips", "5.15.0-164-fips"):
                archive.create_deb(
                    "linux-image-%s" % abi,
                    dependencies={"Provides": "linux-image"},
                    extra_tags={"Source": "linux-signed-fips"},
                )
                archive.create_deb(
                    "linux-image-hmac-%s" % abi,
                    dependencies={"Depends": "linux-image-%s" % abi},
                    extra_tags={"Source": "linux-signed-fips"},
                )
                archive.create_deb(
                    "linux-headers-%s" % abi, extra_tags={"Source": "linux-fips"}
                )

            # Metapackages
            archive.create_deb(
                "linux-image-fips",
                dependencies={
                    "Depends": "linux-image-5.15.0-164-fips, "
                    "linux-image-hmac-5.15.0-164-fips"
                },
                extra_tags={"Source": "linux-meta-fips"},
            )
            archive.create_deb(
                "linux-headers-fips",
                dependencies={"Depends": "linux-headers-5.15.0-164-fips"},
                extra_tags={"Source": "linux-meta-fips"},
            )
            archive.create_deb(
                "linux-fips",
                dependencies={"Depends": "linux-image-fips, linux-headers-fips"},
                extra_tags={"Source": "linux-meta-fips"},
            )

            chroot.add_repository(archive.path, True, False)

            apt_pkg.init_config()
            dpkg_status = os.path.abspath(
                os.path.join(chroot.path, "var", "lib", "dpkg", "status")
            )
            apt_pkg.config.set("Dir::State::status", dpkg_status)
            apt_pkg.init_system()
            cache = apt_pkg.Cache(None)
            depcache = apt_pkg.DepCache(cache)

            # Install kernel packages
            for pkg in (
                "linux-image-5.15.0-163-fips",
                "linux-image-hmac-5.15.0-163-fips",
                "linux-headers-5.15.0-163-fips",
                "linux-image-5.15.0-164-fips",
                "linux-image-hmac-5.15.0-164-fips",
                "linux-headers-5.15.0-164-fips",
                "linux-image-fips",
                "linux-headers-fips",
                "linux-fips",
            ):
                package = cache.__getitem__(pkg)
                depcache.mark_install(package)

            kernel_detection = UbuntuDrivers.kerneldetection.KernelDetection(cache)

            # dpkg --compare-versions prints its warnings straight to fd 2
            with tempfile.TemporaryFile() as stderr:
                saved_stderr = os.dup(2)
                os.dup2(stderr.fileno(), 2)
                try:
                    linux = kernel_detection.get_linux_metapackage()
                    linux_image = kernel_detection.get_linux_image_metapackage()
                finally:
                    os.dup2(saved_stderr, 2)
                    os.close(saved_stderr)
                stderr.seek(0)
                self.assertNotIn(b"dpkg: warning", stderr.read())

            self.assertEqual(linux, "linux-fips")
            self.assertEqual(linux_image, "linux-image-fips")
            linux_headers = kernel_detection.get_linux_headers_metapackage()
            self.assertEqual(linux_headers, "linux-headers-fips")
            linux_version = kernel_detection.get_linux_version()
            self.assertEqual(linux_version, "5.15.0-164-fips")
        finally:
            chroot.remove()


if __name__ == "__main__":
    if "umockdev" not in os.environ.get("LD_PRELOAD", ""):
        sys.stderr.write("This test suite needs to be run under umockdev-wrapper\n")
        sys.exit(1)

    unittest.main()
