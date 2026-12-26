"""Hardware and driver package detection functionality for Ubuntu systems."""

# (C) 2012 Canonical Ltd.
# Author: Martin Pitt <martin.pitt@ubuntu.com>
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.

import os
import logging
import fnmatch
import glob
import subprocess
import functools
import re
import json
from typing import (
    Optional,
    Dict,
    List,
    Set,
    Tuple,
    Any,
    TypedDict,
    NamedTuple,
    FrozenSet,
)
from functools import cmp_to_key

import apt_pkg

from UbuntuDrivers import kerneldetection


class DriverInfo(TypedDict, total=False):
    """Type definition for individual driver information."""

    free: bool
    builtin: bool
    from_distro: bool
    recommended: bool
    support: Optional[str]
    open_preferred: bool


class DeviceInfo(TypedDict, total=False):
    """Type definition for device information with associated drivers."""

    modalias: str
    midr: str
    vendor: str
    model: str
    drivers: Dict[str, DriverInfo]
    manual_install: bool


class PackageInfo(TypedDict, total=False):
    """Type definition for driver package information dictionaries."""

    modalias: str
    midr: str
    syspath: str
    midr_syspath: str
    plugin: str
    free: bool
    from_distro: bool
    vendor: str
    model: str
    recommended: bool
    support: Optional[str]
    open_preferred: bool
    metapackage: str
    is_custom_pinned_driver: bool


system_architecture = ""
lookup_cache: Dict[str, Dict[str, Any]] = {}
custom_supported_gpus_json = "/etc/custom_supported_gpus.json"
custom_supported_gpus_oem_glob = "/usr/share/oem-*-meta/custom_supported_gpus.json"


# A full MIDR_EL1 value read from the system and parsed into
# its constituent fields
class SystemMidr(NamedTuple):
    implementer: int
    variant: int
    architecture: int
    part_number: int
    revision: int


# A set of MIDR_EL1 fields parsed from a package's d/control.
# This is separated from SystemMidr since it represents
# partial constraints rather than a full MIDR value.
# Treat an undefined field as unconstrained, not 0.
MidrFields = FrozenSet[Tuple[str, int]]
MIDR_FIELD_MAX = {
    "implementer": 0xFF,
    "variant": 0xF,
    "architecture": 0xF,
    "part_number": 0xFFF,
    "revision": 0xF,
}


def parse_midr(value: str) -> Optional[SystemMidr]:
    """Decode a 0x-prefixed MIDR string into its five MIDR_EL1 fields.

    Return None for invalid input or values outside the 32-bit range.
    """
    if not value.startswith("0x"):
        return None

    try:
        midr = int(value, 16)
    except ValueError:
        return None

    if not 0 <= midr <= 0xFFFFFFFF:
        return None

    return SystemMidr(
        implementer=(midr >> 24) & MIDR_FIELD_MAX["implementer"],
        variant=(midr >> 20) & MIDR_FIELD_MAX["variant"],
        architecture=(midr >> 16) & MIDR_FIELD_MAX["architecture"],
        part_number=(midr >> 4) & MIDR_FIELD_MAX["part_number"],
        revision=midr & MIDR_FIELD_MAX["revision"],
    )


def parse_midr_fields(value: str) -> Optional[MidrFields]:
    """Parse comma-separated name:0xvalue constraints from a Midr header.

    Omitted fields are unconstrained. Return None for empty input, unknown or
    duplicate fields, invalid hexadecimal values, or out-of-range values.
    """
    fields = []
    seen = set()
    for item in value.split(","):
        try:
            name, field_value = (part.strip() for part in item.split(":", 1))
        except ValueError:
            return None

        # Fail if the field name has been seen - should never accept a duplicate
        # (potentially conflicting) value
        if name not in MIDR_FIELD_MAX or name in seen:
            return None
        if not field_value.startswith("0x"):
            return None

        try:
            parsed_value = int(field_value, 16)
        except ValueError:
            return None
        if not 0 <= parsed_value <= MIDR_FIELD_MAX[name]:
            return None

        fields.append((name, parsed_value))
        seen.add(name)

    return frozenset(fields) or None


class NvidiaPkgNameInfo(object):
    """Class to process NVIDIA package names"""

    def __init__(self, pkg_name: str) -> None:
        self._pkg_name = pkg_name
        self._obsolete_name_scheme = False
        self._server = False
        self._open = False
        self._major_ver = -1
        self._flavour = ""
        self.is_valid = False
        self._process_name(self._pkg_name)

    def _process_name(self, name: str) -> None:
        if "nvidia" not in name:
            logging.debug(
                "NvidiaPkgNameInfo: %s is not an NVIDIA package. Skipping", name
            )
            return

        pattern = re.compile("nvidia-([0-9]+)")
        match = pattern.match(name)

        # Obsolete naming such as nvidia-340
        if match:
            self._obsolete_name_scheme = True
            self._major_ver = int(match.group(1))
            self._flavour = str(self._major_ver)
            self.is_valid = True
            return

        # Recent naming such as nvidia-driver-525
        pattern = re.compile("nvidia-driver-([0-9]+)(.*)")
        match = pattern.match(name)

        if match:
            self._server = match.group(0).find("-server") != -1
            self._open = match.group(0).find("-open") != -1
            self._flavour = "%s%s%s" % (
                match.group(1),
                "-server" if self._server else "",
                "-open" if self._open else "",
            )
            self._major_ver = int(match.group(1))
            self.is_valid = True

        # Recent naming such as nvidia-headless[-no-dkms]-525 for gpgpu
        pattern = re.compile("nvidia-headless(.*)-([0-9]+)(.*)")
        match = pattern.match(name)

        if match:
            self._server = match.group(0).find("-server") != -1
            self._open = match.group(0).find("-open") != -1
            self._flavour = "%s%s%s" % (
                match.group(2),
                "-server" if self._server else "",
                "-open" if self._open else "",
            )
            self._major_ver = int(match.group(2))
            self.is_valid = True

    def has_obsolete_name_scheme(self) -> bool:
        return self._obsolete_name_scheme

    def is_server(self) -> bool:
        return self._server

    def is_open(self) -> bool:
        return self._open

    def get_major_version(self) -> int:
        return self._major_ver

    def get_flavour(self) -> str:
        return self._flavour


def get_apt_arch() -> str:
    """Cache system architecture"""
    global system_architecture
    if not system_architecture:
        system_architecture = apt_pkg.get_architectures()[0]
    return system_architecture


def _system_modalias_paths(sys_path: Optional[str] = None) -> Dict[str, List[str]]:
    """Get modaliases present in the system, with all devices that have them.

    This ignores devices whose drivers are statically built into the kernel, as
    you cannot replace them with other driver packages anyway.

    Return a modalias → list of sysfs paths map. Identical devices share the
    same modalias, so there can be more than one path.
    """
    aliases: Dict[str, List[str]] = {}
    devices = f"{sys_path}/devices" if sys_path else "/sys/devices"
    for path, dirs, files in os.walk(devices):
        modalias = None

        # most devices have modalias files
        if "modalias" in files:
            try:
                with open(os.path.join(path, "modalias")) as f:
                    modalias = f.read().strip()
            except IOError as e:
                logging.debug(
                    "system_modaliases(): Cannot read %s/modalias: %s", path, e
                )
                continue

        # devices on SSB bus only mention the modalias in the uevent file (as
        # of 2.6.24)
        elif "ssb" in path and "uevent" in files:
            with open(os.path.join(path, "uevent")) as fd:
                for line in fd:
                    if line.startswith("MODALIAS="):
                        modalias = line.split("=", 1)[1].strip()
                        break

        if not modalias:
            continue

        # ignore drivers which are statically built into the kernel
        driverlink = os.path.join(path, "driver")
        modlink = os.path.join(driverlink, "module")
        if os.path.islink(driverlink) and not os.path.islink(modlink):
            # logging.debug('system_modaliases(): ignoring device %s which has no module (built into kernel)', path)
            continue

        aliases.setdefault(modalias, []).append(path)

    return aliases


def system_modaliases(sys_path: Optional[str] = None) -> Dict[str, str]:
    """Get modaliases present in the system.

    This ignores devices whose drivers are statically built into the kernel, as
    you cannot replace them with other driver packages anyway.

    Return a modalias → sysfs path map.
    """
    return {
        alias: paths[-1] for alias, paths in _system_modalias_paths(sys_path).items()
    }


def dmidecode_aliases() -> Dict[str, str]:
    aliases: dict[str, str] = {}
    aliases.update(_dmidecode_processor_modaliases())
    return aliases


def _get_dmidecode_string(value: str) -> str:
    try:
        proc = subprocess.run(
            ["dmidecode", "--string", value],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logging.debug("_get_dmidecode_string(): could not run dmidecode: %s", e)
        return ""

    if proc.returncode != 0:
        logging.debug(
            "_get_dmidecode_string(): dmidecode exited with %s: %s",
            proc.returncode,
            proc.stderr.strip(),
        )
        return ""
    return proc.stdout.strip()


def _normalize_dmidecode_value(value: str) -> str:
    """Normalize program output for comparison.

    Removes spaces and replaces commas with nothing. This is a best-effort
    attempt to make the output of commands more comparable across different
    systems. It is not guaranteed to be perfect, but it should be good enough
    for most cases.
    """
    # these are characters also used in the mapping logic in apt_cache_map
    # space is also added to this list for safety
    to_replace = [" ", ",", "(", ")", ":"]
    for c in to_replace:
        value = value.replace(c, "")
    return value


def _dmidecode_processor_modaliases() -> Dict[str, str]:
    """Collect processor specific aliases using dmidecode.

    Uses `dmidecode --string processor-xx` as the source.
    A failure yields an empty dictionary or a partially filled dictionary.
    """
    aliases: Dict[str, str] = {}
    for entry in ["family", "manufacturer", "version", "frequency"]:
        ret = _get_dmidecode_string(f"processor-{entry}")
        if not ret:
            continue
        ret = _normalize_dmidecode_value(ret)
        aliases["dmidecode:processor:" + entry + ":" + ret] = "dmidecode"
    return aliases


def system_midrs(sys_path: Optional[str] = None) -> Dict[str, str]:
    """Get unique MIDR values present in the system.

    Read cpu*/regs/identification/midr_el1 under the supplied sysfs root
    (default /sys), skipping unreadable or invalid values. Return normalized
    MIDR strings mapped to their containing identification directories, keeping
    one path per distinct value so heterogeneous CPU types are all represented.
    """
    midrs = {}
    cpus = f"{sys_path}/devices/system/cpu" if sys_path else "/sys/devices/system/cpu"
    pattern = os.path.join(
        glob.escape(cpus), "cpu[0-9]*", "regs", "identification", "midr_el1"
    )
    for midr_path in glob.iglob(pattern):
        path = os.path.dirname(midr_path)
        try:
            with open(midr_path) as midr_file:
                midr = midr_file.read().strip()
        except IOError as e:
            logging.debug("system_midrs(): Cannot read %s: %s", midr_path, e)
            continue

        parsed_midr = parse_midr(midr)
        if parsed_midr is None:
            logging.debug(
                "system_midrs(): Invalid MIDR value in %s: %s", midr_path, midr
            )
            continue

        # big.LITTLE systems match all packages matching any of their CPU types.
        midrs[f"0x{int(midr, 0):016x}"] = path

    return midrs


def _check_video_abi_compat(apt_cache: apt_pkg.Cache, package: apt_pkg.Package) -> bool:
    xorg_video_abi = None

    if package.name.startswith("nvidia-driver-"):
        xorg_driver_name = package.name.replace(
            "nvidia-driver-", "xserver-xorg-video-nvidia-"
        )
        try:
            package = apt_cache[xorg_driver_name]
        except KeyError:
            logging.debug(
                "Cannot find %s package in the cache. Cannot check ABI"
                % (xorg_driver_name)
            )
            return True

    depcache = apt_pkg.DepCache(apt_cache)
    candidate = depcache.get_candidate_ver(package)

    needs_video_abi = False
    try:
        for dep_list in candidate.depends_list_str.get("Depends"):
            for dep_name, dep_ver, dep_op in dep_list:
                if dep_name.startswith("xorg-video-abi-"):
                    needs_video_abi = True
                    break
    except (KeyError, TypeError):
        logging.debug(
            "The %s package seems to have no dependencies. Skipping ABI check"
            % (package)
        )
        needs_video_abi = False

    if not needs_video_abi:
        logging.debug(
            "Skipping check for %s since it does not depend on video abi" % package.name
        )
        return True

    # determine current X.org video driver ABI
    try:
        xorg_core = apt_cache["xserver-xorg-core"]
    except KeyError:
        logging.debug("xserver-xorg-core not available, cannot check ABI")
        return True

    candidate = depcache.get_candidate_ver(xorg_core)

    for provides_name, provides_ver, p_version in candidate.provides_list:
        if provides_name.startswith("xorg-video-abi-"):
            xorg_video_abi = provides_name

    if xorg_video_abi:
        abi_pkg = apt_cache[xorg_video_abi]
        for dep in abi_pkg.rev_depends_list:  # type: ignore[attr-defined]
            if dep.parent_pkg.name == package.name:
                return True

        logging.debug(
            "Driver package %s is incompatible with current X.org server ABI %s",
            package.name,
            xorg_video_abi,
        )
        logging.debug(
            "%s is not in %s"
            % (package, [x.parent_pkg for x in abi_pkg.rev_depends_list])  # type: ignore[attr-defined]
        )
        return False

    return True


def apt_cache_map(
    apt_cache: apt_pkg.Cache, key: str
) -> Dict[str, Tuple[Any, Dict[str, Set[str]]]]:
    """Build a key map from an apt_pkg.Cache object.

    This filters out uninstallable video drivers (i.e., which depend on a video
    ABI that xserver-xorg-core does not provide).

    Return a map bus -> modalias -> [package, ...], where "bus" is the prefix of
    the modalias up to the first ':' (e. g. "pci" or "usb").
    """
    depcache = apt_pkg.DepCache(apt_cache)
    records = apt_pkg.PackageRecords(apt_cache)

    result: Dict[str, Dict[str, Set[str]]] = {}
    for package in apt_cache.packages:
        # skip packages without the correct key field
        try:
            candidate = depcache.get_candidate_ver(package)
            records.lookup(candidate.file_list[0])
            m = records[key]
            if not m:
                continue
        except (KeyError, AttributeError, UnicodeDecodeError):
            continue

        # skip foreign architectures, we usually only want native
        # driver packages
        if package.architecture not in ("all", get_apt_arch()):
            continue

        if not _check_video_abi_compat(apt_cache, package):
            continue

        try:
            for part in m.split(")"):
                part = part.strip(", ")
                if not part:
                    continue
                module, lst = part.split("(")
                for alias in lst.split(","):
                    alias = alias.strip()
                    bus = alias.split(":", 1)[0]
                    result.setdefault(bus, {}).setdefault(alias, set()).add(
                        package.name
                    )
        except ValueError:
            logging.error(
                "Package %s has invalid %s header: %s" % (package.name, key, m)
            )

    result2: Dict[str, Tuple[Any, Dict[str, Set[str]]]] = {}
    for bus, alias_map in result.items():
        pat = re.compile(
            "|".join([fnmatch.translate(pat) for pat in alias_map.keys()]),
            re.IGNORECASE,
        )
        result2[bus] = (pat, alias_map)

    return result2


def apt_cache_midrs_map(
    apt_cache: apt_pkg.Cache,
) -> Dict[MidrFields, Set[str]]:
    """Map parsed Midr constraints to sets of package names in the apt cache.

    Use candidate package headers, accepting native or architecture-independent
    packages and skipping missing or invalid Midr headers.
    """
    depcache = apt_pkg.DepCache(apt_cache)
    records = apt_pkg.PackageRecords(apt_cache)
    midr_map: Dict[MidrFields, Set[str]] = {}

    for package in apt_cache.packages:
        try:
            candidate = depcache.get_candidate_ver(package)
            records.lookup(candidate.file_list[0])
            value = records["Midr"]
            if not value:
                continue
        except (KeyError, AttributeError, UnicodeDecodeError):
            continue

        if package.architecture not in ("all", get_apt_arch()):
            continue

        fields = parse_midr_fields(value)
        if fields is None:
            logging.debug(
                "Package %s has invalid Midr value: %s",
                package.name,
                value,
            )
            continue
        midr_map.setdefault(fields, set()).add(package.name)

    return midr_map


def apt_cache_modalias_map(
    apt_cache: apt_pkg.Cache,
) -> Dict[str, Tuple[Any, Dict[str, Set[str]]]]:
    return apt_cache_map(apt_cache, key="Modaliases")


def path_get_custom_supported_gpus() -> str:
    """Return the highest-priority custom_supported_gpus.json path.

    The file is looked up under /etc and under /usr/share/oem-*-meta. The file
    under /etc takes precedence; if it does not exist, a file shipped by an
    oem-*-meta package is used instead. If no file exists, the default /etc path
    is returned.
    """
    if os.path.exists(custom_supported_gpus_json):
        return custom_supported_gpus_json

    for path in sorted(glob.glob(custom_supported_gpus_oem_glob)):
        if os.path.exists(path):
            logging.debug("Using custom_supported_gpus.json from %s" % path)
            return path

    return custom_supported_gpus_json


def package_get_nv_allowing_driver(did: str) -> Optional[str]:
    """Get nvidia allowing driver for specific devices.

    did: 0x1234
    Return the situable nvidia driver version for it.
    """
    path = path_get_custom_supported_gpus()
    version = None
    try:
        with open(path, "r") as stream:
            try:
                gpus = list(json.load(stream)["chips"])
                for gpu in gpus:
                    if gpu["devid"] == did:
                        version = gpu["branch"].split(".")[0]
                        logging.info(
                            "Found a specific nv driver version %s for %s(%s)"
                            % (version, gpu["name"], did)
                        )
                        break
            except Exception:
                logging.debug(
                    "package_get_nv_allowing_driver(): unexpected json detected."
                )
                pass
    except Exception:
        logging.debug("package_get_nv_allowing_driver(): unable to read %s" % path)
        pass
    return version


def packages_for_modalias(
    apt_cache: apt_pkg.Cache,
    modalias: str,
    modalias_map: Optional[Dict[str, Tuple[Any, Dict[str, Set[str]]]]] = None,
) -> List["apt_pkg.Package"]:
    """Search packages which match the given modalias.

    Return every package that matches the modalias, including all NVIDIA driver
    alternatives. Any pruning of candidate drivers (e.g. collapsing the NVIDIA
    driver alternatives to a series pinned by custom_supported_gpus.json) is
    intentionally left to the filtering stage (see auto_install_filter), so that
    the pinning decision is made once over the combined candidate set of all
    devices rather than per device.

    Return a list of apt.Package objects.
    """
    pkgs: Set[str] = set()

    if modalias_map is None:
        modalias_map = apt_cache_modalias_map(apt_cache)

    pat, bus_map = modalias_map.get(modalias.split(":", 1)[0], (None, {}))
    vid, did = _get_vendor_model_from_alias(modalias)
    nvamd = None
    found = 0
    if vid == "10DE":
        nvamd = package_get_nv_allowing_driver("0x" + did)
        if nvamd is not None:
            nvamdn = "nvidia-driver-%s" % nvamd
            nvamda = "pci:v000010DEd0000%s*" % did
            for pkg in apt_cache.packages:
                if pkg.get_fullname().split(":")[0] == nvamdn:
                    bus_map[nvamda] = set([nvamdn])
                    found = 1
        if nvamd is not None and not found:
            logging.debug("%s is not in the package pool." % nvamdn)

    if not found:
        if pat is None or not pat.match(modalias):
            return []

    for alias in bus_map:
        if fnmatch.fnmatchcase(modalias.lower(), alias.lower()):
            for p in bus_map[alias]:
                pkgs.add(p)

    return [apt_cache[p] for p in pkgs]


def packages_for_midr(
    apt_cache: apt_pkg.Cache,
    midr: str,
    midr_map: Optional[Dict[MidrFields, Set[str]]] = None,
) -> List["apt_pkg.Package"]:
    """Return packages whose specified Midr fields all match the given MIDR.

    Unspecified fields impose no constraint; invalid MIDR input returns an
    empty list. Reuse midr_map when supplied, otherwise build it from apt_cache.
    """
    if midr_map is None:
        midr_map = apt_cache_midrs_map(apt_cache)

    parsed_midr = parse_midr(midr)
    if parsed_midr is None:
        return []

    packages = set()
    for fields, matching_packages in midr_map.items():
        if all(getattr(parsed_midr, name) == value for name, value in fields):
            packages.update(matching_packages)

    return [apt_cache[package] for package in packages]


def _is_package_free(apt_cache: apt_pkg.Cache, pkg: apt_pkg.Package) -> bool:
    depcache = apt_pkg.DepCache(apt_cache)
    candidate = depcache.get_candidate_ver(pkg)
    assert candidate is not None
    # it would be better to check the actual license, as we do not have
    # the component for third-party packages; but this is the best we can do
    # at the moment
    #
    # We can assume the NVIDIA packages to be non-free
    if pkg.name.startswith("nvidia"):
        return False

    records = apt_pkg.PackageRecords(apt_cache)
    records.lookup(candidate.file_list[0])

    for pfile, _ in pkg.version_list[0].file_list:
        if not pfile.component:
            # This is probably from the test suite
            try:
                component = records["Component"]
                return component not in ("restricted", "multiverse")
            except KeyError:
                return False
        else:
            if pfile.component in ("restricted", "multiverse"):
                return False
    return True


def _is_package_from_distro(apt_cache: apt_pkg.Cache, pkg: apt_pkg.Package) -> bool:
    depcache = apt_pkg.DepCache(apt_cache)
    candidate = depcache.get_candidate_ver(pkg)
    if candidate is None:
        return False

    try:
        return candidate.file_list[0][0].origin == "Ubuntu"
    except KeyError:
        return False


def _pkg_get_open_preference(
    apt_cache: apt_pkg.Cache, pkg: apt_pkg.Package
) -> Optional[Any]:
    """Determine if -open package is preferred from apt Package object"""
    depcache = apt_pkg.DepCache(apt_cache)
    candidate = depcache.get_candidate_ver(pkg)
    records = apt_pkg.PackageRecords(apt_cache)
    records.lookup(candidate.file_list[0])

    try:
        preference = records["Prefer-Variant"]
    except (KeyError, AttributeError):
        logging.debug(
            "_pkg_get_open_preference %s: package has Prefer-Open header, cannot determine",
            pkg.name,
        )
        return False

    if preference not in ("Open", "Closed"):
        logging.debug(
            "_pkg_get_open_preference %s: package has invalid Prefer-Open %s"
            "header, cannot determine preference",
            pkg.name,
            preference,
        )
        return None

    return preference


def _pkg_get_module(apt_cache: apt_pkg.Cache, pkg: apt_pkg.Package) -> Optional[str]:
    """Determine module name from apt Package object"""
    depcache = apt_pkg.DepCache(apt_cache)
    candidate = depcache.get_candidate_ver(pkg)
    records = apt_pkg.PackageRecords(apt_cache)
    records.lookup(candidate.file_list[0])

    try:
        m = records["Modaliases"]
    except (KeyError, AttributeError):
        logging.debug(
            "_pkg_get_module %s: package has no Modaliases header, cannot determine module",
            pkg.name,
        )
        return None

    paren = m.find("(")
    if paren <= 0:
        logging.debug(
            "_pkg_get_module %s: package has invalid Modaliases header, cannot determine module",
            pkg.name,
        )
        return None

    module = m[:paren]
    return module


def _pkg_get_support(apt_cache: apt_pkg.Cache, pkg: apt_pkg.Package) -> Optional[str]:
    """Determine support level from apt Package object"""

    depcache = apt_pkg.DepCache(apt_cache)
    candidate = depcache.get_candidate_ver(pkg)
    records = apt_pkg.PackageRecords(apt_cache)
    records.lookup(candidate.file_list[0])

    try:
        support = records["Support"]
    except (KeyError, AttributeError):
        logging.debug(
            "_pkg_get_support %s: package has no Support header, cannot determine support level",
            pkg.name,
        )
        return None

    if support not in ("PB", "NFB", "LTSB", "Legacy"):
        logging.debug(
            "_pkg_get_support %s: package has invalid Support %s"
            "header, cannot determine support level",
            pkg.name,
            support,
        )
        return None

    return support


def _is_nv_allowing_runtimepm_supported(alias: str, ver: str) -> bool:
    """alias: e.g. pci:v000010DEd000024BAsv0000103Csd000089C6bc03sc00i00"""
    result = re.search("pci:v0000(.*)d0000(.*)sv(.*)", alias)
    if not result:
        return False
    vid = result.group(1)
    did = result.group(2)
    if vid != "10DE":
        return False
    did = "0x%s" % did
    path = path_get_custom_supported_gpus()
    try:
        with open(path, "r") as stream:
            try:
                gpus = list(json.load(stream)["chips"])
                for gpu in gpus:
                    if gpu["devid"] == did and "runtimepm" in gpu["features"]:
                        # branch may carry a variant/point suffix such as
                        # "580-open" or "580.1234"; compare the numeric series.
                        branch_series = gpu["branch"].split(".")[0].split("-")[0]
                        if branch_series == ver:
                            logging.info("Found runtimepm supports on %s." % did)
                            return True
                logging.debug("%s has no matched driver to support runtimepm" % did)
            except Exception:
                logging.debug(
                    "_is_nv_allowing_runtimepm_supported(): unexpected json detected"
                )
                pass
    except Exception:
        logging.debug("_is_nv_allowing_runtimepm_supported(): unable to read %s" % path)
        pass
    return False


def _is_runtimepm_supported(
    apt_cache: apt_pkg.Cache, pkg: apt_pkg.Package, alias: str
) -> bool:
    """Check if the package supports runtimepm for the given modalias"""
    try:
        depcache = apt_pkg.DepCache(apt_cache)
        candidate = depcache.get_candidate_ver(pkg)
        records = apt_pkg.PackageRecords(apt_cache)
        records.lookup(candidate.file_list[0])
        section = apt_pkg.TagSection(records.record)
        ver = candidate.ver_str.split(".")[0]
        m = section["PmAliases"]
    except (KeyError, AttributeError, UnicodeDecodeError):
        return False
    else:
        if m.find("nvidia(") != 0:
            return False

        n = m[m.find("(") + 1 : m.find(")")]
        modaliases = n.split(", ")
        if _is_nv_allowing_runtimepm_supported(alias, ver):
            return True
        return any(
            fnmatch.fnmatch(alias.lower(), regex.lower()) for regex in modaliases
        )


def is_wayland_session() -> bool:
    """Check if the current session in on Wayland"""
    return (
        os.environ.get("XDG_SESSION_TYPE", "") == "wayland"
        or os.environ.get("WAYLAND_DISPLAY") is not None
    )


def _is_manual_install(apt_cache: apt_pkg.Cache, pkg: apt_pkg.Package) -> bool:
    """Determine if the kernel module from an apt.Package is manually installed."""

    if pkg.current_ver:
        return False

    # special case, as our packages suffix the kmod with _version
    module: Optional[str]
    if pkg.name.startswith("nvidia"):
        module = "nvidia"
    elif pkg.name.startswith("fglrx"):
        module = "fglrx"
    else:
        module = _pkg_get_module(apt_cache, pkg)

    if not module:
        return False

    try:
        modinfo = subprocess.Popen(
            ["modinfo", module], stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        modinfo.communicate()
    except (OSError, FileNotFoundError, subprocess.CalledProcessError) as e:
        logging.debug("_is_manual_install failed: %s", str(e))
        return False
    else:
        if modinfo.returncode == 0:
            logging.debug(
                "_is_manual_install %s: builds module %s which is available, manual install",
                pkg.name,
                module,
            )
            return True

    logging.debug(
        "_is_manual_install %s: builds module %s which is not available, no manual install",
        pkg.name,
        module,
    )
    return False


def _get_db_name(syspath: str, alias: str) -> Tuple[Optional[str], Optional[str]]:
    """Return (vendor, model) names for given device.

    Values are None if unknown.
    """
    try:
        out = subprocess.check_output(
            ["systemd-hwdb", "query", alias], universal_newlines=True
        )
    except (OSError, subprocess.CalledProcessError) as e:
        logging.debug(
            "_get_db_name(%s, %s): systemd-hwdb failed: %s", syspath, alias, str(e)
        )
        return (None, None)

    logging.debug("_get_db_name: output\n%s\n", out)

    vendor = None
    model = None
    for line in out.splitlines():
        (k, v) = line.split("=", 1)
        if "_VENDOR" in k:
            vendor = v
        if "_MODEL" in k:
            model = v

    logging.debug(
        '_get_db_name(%s, %s): vendor "%s", model "%s"', syspath, alias, vendor, model
    )
    return (vendor, model)


def _is_open_preferred(apt_cache: apt_pkg.Cache, pkg: apt_pkg.Package) -> bool:
    if not pkg.name.startswith("nvidia-"):
        return False

    preference = _pkg_get_open_preference(apt_cache, pkg)
    if preference is None:
        nvidia_info = NvidiaPkgNameInfo(pkg.name)
        if nvidia_info.get_major_version() >= 560:
            logging.debug("_is_open_preferred(%s): True", pkg.name)
            return True
    elif preference == "Open":
        logging.debug("_is_open_preferred(%s): True", pkg.name)
        return True

    logging.debug("_is_open_preferred(%s): False", pkg.name)
    return False


def set_nvidia_kms(value: bool) -> None:
    """Set KMS on or off for NVIDIA"""
    nvidia_kms_file = "/lib/modprobe.d/nvidia-kms.conf"
    kms_text = """# This file was generated by ubuntu-drivers
# Set value to 1 to enable modesetting, 0 to disable it
options nvidia-drm modeset=%d\n""" % (
        value
    )
    kms_fd = open(nvidia_kms_file, "w")
    kms_fd.write(kms_text)
    kms_fd.close()


def system_driver_packages(
    apt_cache: Optional[apt_pkg.Cache] = None,
    sys_path: Optional[str] = None,
    freeonly: bool = False,
    include_oem: bool = True,
) -> Dict[str, PackageInfo]:
    """Get driver packages that are available for the system.

    This calls system_modaliases() to determine the system's hardware and then
    queries apt about which packages provide drivers for those. It also adds
    available packages from detect_plugin_packages().

    If you already have an apt_pkg.Cache() object, you should pass it as an
    argument for efficiency. If not given, this function creates a temporary
    one by itself.

    If freeonly is set to True, only free packages (from main and universe) are
    considered

    Return a dictionary which maps package names to information about them:

      driver_package → {'modalias': 'pci:...', ...}

    Available information keys are:
      'modalias':    Modalias for the device that needs this driver (not for
                     drivers from detect plugins)
      'syspath':     sysfs directory for the device that needs this driver
                     (not for drivers from detect plugins)
      'midr':        MIDR value of a matching CPU, if detected.
      'midr_syspath':sysfs identification directory of that CPU.
      'plugin':      Name of plugin that detected this package (only for
                     drivers from detect plugins)
      'free':        Boolean flag whether driver is free, i. e. in the "main"
                     or "universe" component.
      'from_distro': Boolean flag whether the driver is shipped by the distro;
                     if not, it comes from a (potentially less tested/trusted)
                     third party source.
      'vendor':      Human readable vendor name, if available.
      'model':       Human readable product name, if available.
      'recommended': Some drivers (nvidia, fglrx) come in multiple variants and
                     versions; these have this flag, where exactly one has
                     recommended == True, and all others False.
      'is_custom_pinned_driver':
                     Boolean flag set on the NVIDIA driver series that a custom
                     configuration (custom_supported_gpus.json) pins for one of
                     the system's devices. All applicable drivers are always
                     returned; this flag lets the filtering stage
                     (auto_install_filter) collapse the NVIDIA driver
                     alternatives to the pinned series when auto-installing.

    All applicable drivers are returned. When a custom configuration
    (custom_supported_gpus.json) pins a specific NVIDIA driver series, that
    series is additionally flagged as recommended and as
    is_custom_pinned_driver.
    """
    modaliases = system_modaliases(sys_path)
    midrs = system_midrs(sys_path)

    if not apt_cache:
        try:
            apt_cache = apt_pkg.Cache(None)
        except Exception as ex:
            logging.error(ex)
            return {}

    # Determine which NVIDIA drivers are pinned by the custom configuration
    # so that they can be prioritized as the recommended candidate.
    custom_nvidia_packages = set()
    for alias in modaliases:
        vid, did = _get_vendor_model_from_alias(alias)
        if vid == "10DE":
            nvamd = package_get_nv_allowing_driver("0x" + did)
            if nvamd is not None:
                custom_nvidia_packages.add("nvidia-driver-%s" % nvamd)

    packages = {}
    modalias_map = apt_cache_modalias_map(apt_cache)
    for alias, syspath in modaliases.items():
        for p in packages_for_modalias(apt_cache, alias, modalias_map=modalias_map):
            if freeonly and not _is_package_free(apt_cache, p):
                continue
            if not include_oem and fnmatch.fnmatch(p.name, "oem-*-meta"):
                continue
            packages[p.name] = {
                "modalias": alias,
                "syspath": syspath,
                "free": _is_package_free(apt_cache, p),
                "from_distro": _is_package_from_distro(apt_cache, p),
                "support": _pkg_get_support(apt_cache, p),
                "runtimepm": _is_runtimepm_supported(apt_cache, p, alias),
                "open_preferred": _is_open_preferred(apt_cache, p),
            }
            (vendor, model) = _get_db_name(syspath, alias)
            if vendor is not None:
                packages[p.name]["vendor"] = vendor
            if model is not None:
                packages[p.name]["model"] = model

    if midrs:
        midr_map = apt_cache_midrs_map(apt_cache)
        for midr, syspath in midrs.items():
            for p in packages_for_midr(apt_cache, midr, midr_map=midr_map):
                if freeonly and not _is_package_free(apt_cache, p):
                    continue
                if not include_oem and fnmatch.fnmatch(p.name, "oem-*-meta"):
                    continue
                packages.setdefault(p.name, {}).update(
                    {
                        "midr": midr,
                        "midr_syspath": syspath,
                        "free": _is_package_free(apt_cache, p),
                        "from_distro": _is_package_from_distro(apt_cache, p),
                        "support": _pkg_get_support(apt_cache, p),
                        "open_preferred": _is_open_preferred(apt_cache, p),
                    }
                )

    # Add "recommended" flags for NVidia alternatives
    nvidia_packages = [p for p in packages if p.startswith("nvidia-")]
    if nvidia_packages:
        # Create a cache for looking up drivers to pick the best
        # candidate
        for key, value in packages.items():
            if key.startswith("nvidia-"):
                lookup_cache[key] = value
        nvidia_packages.sort(key=functools.cmp_to_key(_cmp_gfx_alternatives))
        recommended_pkg = nvidia_packages[-1]
        # Prioritize a custom-configured driver if one applies. The match is
        # intentionally done on the exact package name, so a custom entry of
        # "595" pins "nvidia-driver-595" and never falls back to the "-open"
        # variant, even when that variant is open_preferred. To pin the open
        # variant, the custom configuration must name it explicitly.
        for p in nvidia_packages:
            if p in custom_nvidia_packages:
                recommended_pkg = p
                break
        for p in nvidia_packages:
            packages[p]["recommended"] = p == recommended_pkg

    # Flag the NVIDIA driver series pinned by the custom configuration so that
    # the filtering stage can collapse the alternatives to it when
    # auto-installing. This is done over the combined candidate set of all
    # devices, so a pin for one GPU is not undone by another GPU re-adding the
    # non-pinned alternatives.
    for p in custom_nvidia_packages:
        if p in packages:
            packages[p]["is_custom_pinned_driver"] = True

    # add available packages which need custom detection code
    for plugin, pkgs in detect_plugin_packages(apt_cache).items():
        for p in pkgs:
            try:
                apt_p = apt_cache[p]
                packages[p] = {
                    "free": _is_package_free(apt_cache, apt_p),
                    "from_distro": _is_package_from_distro(apt_cache, apt_p),
                    "plugin": plugin,
                }
            except KeyError:
                logging.debug("Package %s plugin not available. Skipping." % p)

    dmidecode = dmidecode_aliases()
    alias_map = apt_cache_map(apt_cache, key="Dmidecode")
    for alias, _ in dmidecode.items():
        for p in packages_for_modalias(apt_cache, alias, modalias_map=alias_map):
            if freeonly and not _is_package_free(apt_cache, p):
                continue
            if not include_oem and fnmatch.fnmatch(p.name, "oem-*-meta"):
                continue
            packages[p.name] = {
                "modalias": alias,
                "syspath": "",
                "free": _is_package_free(apt_cache, p),
                "from_distro": _is_package_from_distro(apt_cache, p),
                "recommended": True,
                "support": _pkg_get_support(apt_cache, p),
                "runtimepm": _is_runtimepm_supported(apt_cache, p, alias),
                "open_preferred": _is_open_preferred(apt_cache, p),
            }

    return packages


def _get_vendor_model_from_alias(alias: str) -> Tuple[Optional[str], Optional[str]]:
    modalias_pattern = re.compile("(.+):v(.+)d(.+)sv(.+)sd(.+)bc(.+)i.*")

    details = modalias_pattern.match(alias)

    if details:
        return (details.group(2)[4:], details.group(3)[4:])

    return (None, None)


def get_userspace_lrm_meta(apt_cache: apt_pkg.Cache, pkg_name: str) -> Optional[str]:
    assert pkg_name is not None
    metapackage: Optional[str] = None
    """Return nvidia-driver-lrm-$flavour metapackage from the main metapackage.

    This is useful to see whether any such package is available.
    """
    depcache = apt_pkg.DepCache(apt_cache)

    nvidia_info = NvidiaPkgNameInfo(pkg_name)
    if not nvidia_info.is_valid:
        logging.debug("Unsupported driver detected: %s. Skipping" % pkg_name)
        return metapackage

    if nvidia_info.has_obsolete_name_scheme():
        logging.debug("Legacy driver detected: %s. Skipping." % pkg_name)
        return metapackage

    candidate_flavour = nvidia_info.get_flavour()
    candidate = "nvidia-driver-lrm-%s" % (candidate_flavour)

    try:
        package = apt_cache[candidate]
        # skip foreign architectures, we usually only want native
        # driver packages
        package_candidate = depcache.get_candidate_ver(package)
        if candidate and package_candidate.arch in ("all", get_apt_arch()):
            metapackage = candidate
    except KeyError:
        pass

    return metapackage


def _get_headless_no_dkms_metapackage(
    pkg: apt_pkg.Package, apt_cache: apt_pkg.Cache
) -> Optional[str]:
    assert pkg is not None
    metapackage: Optional[str] = None
    """Return headless-no-dkms metapackage from the main metapackage.

    This is useful when dealing with packages such as nvidia-driver-$flavour
    whose headless-no-dkms metapackage would be nvidia-headless-no-dkms-$flavour
    """
    depcache = apt_pkg.DepCache(apt_cache)
    name = pkg.name

    nvidia_info = NvidiaPkgNameInfo(name)
    if not nvidia_info.is_valid:
        logging.debug("Unsupported driver detected: %s. Skipping" % name)
        return metapackage

    if nvidia_info.has_obsolete_name_scheme():
        logging.debug("Legacy driver detected: %s. Skipping." % name)
        return metapackage

    candidate_flavour = nvidia_info.get_flavour()
    candidate = "nvidia-headless-no-dkms-%s" % (candidate_flavour)

    try:
        package = apt_cache[candidate]
        # skip foreign architectures, we usually only want native
        # driver packages
        package_candidate = depcache.get_candidate_ver(package)
        if candidate and package_candidate.arch in ("all", get_apt_arch()):
            metapackage = candidate
    except KeyError:
        pass

    return metapackage


def system_device_specific_metapackages(
    apt_cache: Optional[apt_pkg.Cache] = None,
    sys_path: Optional[str] = None,
    include_oem: bool = True,
) -> Dict[str, PackageInfo]:
    """Get device specific metapackages for this system

    This calls system_modaliases() to determine the system's hardware and then
    queries apt about which packages provide hardware enablement support for
    those.

    If you already have an apt_pkg.Cache() object, you should pass it as an
    argument for efficiency. If not given, this function creates a temporary
    one by itself.

    Return a dictionary which maps package names to information about them:

      driver_package → {'modalias': 'pci:...', ...}

    Available information keys are:
      'modalias':    Modalias for the device that needs this driver (not for
                     drivers from detect plugins)
      'syspath':     sysfs directory for the device that needs this driver
                     (not for drivers from detect plugins)
      'midr':        MIDR value of a matching CPU, if detected.
      'midr_syspath': sysfs identification directory of that CPU.
      'plugin':      Name of plugin that detected this package (only for
                     drivers from detect plugins)
      'free':        Boolean flag whether driver is free, i. e. in the "main"
                     or "universe" component.
      'from_distro': Boolean flag whether the driver is shipped by the distro;
                     if not, it comes from a (potentially less tested/trusted)
                     third party source.
      'vendor':      Human readable vendor name, if available.
      'model':       Human readable product name, if available.
      'recommended': Always True; we always recommend you install these
                     packages.
    """
    if not include_oem:
        return {}

    modaliases = system_modaliases(sys_path)
    midrs = system_midrs(sys_path)

    if not apt_cache:
        try:
            apt_cache = apt_pkg.Cache(None)
        except Exception as ex:
            logging.error(ex)
            return {}

    packages = {}
    modalias_map = apt_cache_modalias_map(apt_cache)
    for alias, syspath in modaliases.items():
        for p in packages_for_modalias(apt_cache, alias, modalias_map=modalias_map):
            if not fnmatch.fnmatch(p.name, "oem-*-meta") and not fnmatch.fnmatch(
                p.name, "hwe-*-meta"
            ):
                continue
            packages[p.name] = {
                "modalias": alias,
                "syspath": syspath,
                "free": _is_package_free(apt_cache, p),
                "from_distro": _is_package_from_distro(apt_cache, p),
                "recommended": True,
                "support": _pkg_get_support(apt_cache, p),
                "open_preferred": _is_open_preferred(apt_cache, p),
            }

    if midrs:
        midr_map = apt_cache_midrs_map(apt_cache)
        for midr, syspath in midrs.items():
            for p in packages_for_midr(apt_cache, midr, midr_map=midr_map):
                if not fnmatch.fnmatch(p.name, "oem-*-meta") and not fnmatch.fnmatch(
                    p.name, "hwe-*-meta"
                ):
                    continue
                packages.setdefault(p.name, {}).update(
                    {
                        "midr": midr,
                        "midr_syspath": syspath,
                        "free": _is_package_free(apt_cache, p),
                        "from_distro": _is_package_from_distro(apt_cache, p),
                        "recommended": True,
                        "support": _pkg_get_support(apt_cache, p),
                        "open_preferred": _is_open_preferred(apt_cache, p),
                    }
                )

    # check for dmidecode based oem-meta or hwe-meta packages
    dmidecode = dmidecode_aliases()
    alias_map = apt_cache_map(apt_cache, key="Dmidecode")
    for alias, _ in dmidecode.items():
        for p in packages_for_modalias(apt_cache, alias, modalias_map=alias_map):
            if not fnmatch.fnmatch(p.name, "oem-*-meta") and not fnmatch.fnmatch(
                p.name, "hwe-*-meta"
            ):
                continue
            packages[p.name] = {
                "modalias": alias,
                "syspath": "",
                "free": _is_package_free(apt_cache, p),
                "from_distro": _is_package_from_distro(apt_cache, p),
                "recommended": True,
                "support": _pkg_get_support(apt_cache, p),
                "runtimepm": _is_runtimepm_supported(apt_cache, p, alias),
                "open_preferred": _is_open_preferred(apt_cache, p),
            }
    return packages


def system_gpgpu_driver_packages(
    apt_cache: Optional[apt_pkg.Cache] = None, sys_path: Optional[str] = None
) -> Dict[str, PackageInfo]:
    """Get driver packages, for gpgpu purposes, that are available for the system.

    This calls system_modaliases() to determine the system's hardware and then
    queries apt about which packages provide drivers for those. Finally, it looks
    for the correct metapackage, by calling _get_headless_no_dkms_metapackage().

    If you already have an apt_pkg.Cache() object, you should pass it as an
    argument for efficiency. If not given, this function creates a temporary
    one by itself.

    Return a dictionary which maps package names to information about them:

      driver_package → {'modalias': 'pci:...', ...}

    Available information keys are:
      'modalias':    Modalias for the device that needs this driver (not for
                     drivers from detect plugins)
      'syspath':     sysfs directory for the device that needs this driver
                     (not for drivers from detect plugins)
      'plugin':      Name of plugin that detected this package (only for
                     drivers from detect plugins)
      'free':        Boolean flag whether driver is free, i. e. in the "main"
                     or "universe" component.
      'from_distro': Boolean flag whether the driver is shipped by the distro;
                     if not, it comes from a (potentially less tested/trusted)
                     third party source.
      'vendor':      Human readable vendor name, if available.
      'model':       Human readable product name, if available.
      'recommended': Some drivers (nvidia, fglrx) come in multiple variants and
                     versions; these have this flag, where exactly one has
                     recommended == True, and all others False.
    """
    vendors_whitelist = ["10de"]
    modaliases = system_modaliases(sys_path)

    if not apt_cache:
        try:
            apt_cache = apt_pkg.Cache(None)
        except Exception as ex:
            logging.error(ex)
            return {}

    packages = {}
    modalias_map = apt_cache_modalias_map(apt_cache)
    for alias, syspath in modaliases.items():
        for p in packages_for_modalias(apt_cache, alias, modalias_map=modalias_map):
            (vendor, model) = _get_db_name(syspath, alias)
            vendor_id, model_id = _get_vendor_model_from_alias(alias)
            if (vendor_id is not None) and (vendor_id.lower() in vendors_whitelist):
                packages[p.name] = {
                    "modalias": alias,
                    "syspath": syspath,
                    "free": _is_package_free(apt_cache, p),
                    "from_distro": _is_package_from_distro(apt_cache, p),
                    "support": _pkg_get_support(apt_cache, p),
                    "open_preferred": _is_open_preferred(apt_cache, p),
                }
                if vendor is not None:
                    packages[p.name]["vendor"] = vendor
                if model is not None:
                    packages[p.name]["model"] = model
                metapackage = _get_headless_no_dkms_metapackage(p, apt_cache)

                if metapackage is not None:
                    packages[p.name]["metapackage"] = metapackage

    # Add "recommended" flags for NVidia alternatives
    nvidia_packages = [p for p in packages if p.startswith("nvidia-")]
    if nvidia_packages:
        # Create a cache for looking up drivers to pick the best
        # candidate
        for key, value in packages.items():
            if key.startswith("nvidia-"):
                lookup_cache[key] = value
        nvidia_packages.sort(key=functools.cmp_to_key(_cmp_gfx_alternatives_gpgpu))
        recommended = nvidia_packages[-1]
        for p in nvidia_packages:
            packages[p]["recommended"] = p == recommended

    # also check dmidecode based aliases
    dmidecode = dmidecode_aliases()
    alias_map = apt_cache_map(apt_cache, key="Dmidecode")
    for alias, _ in dmidecode.items():
        for p in packages_for_modalias(apt_cache, alias, modalias_map=alias_map):
            packages[p.name] = {
                "modalias": alias,
                "syspath": "",
                "free": _is_package_free(apt_cache, p),
                "from_distro": _is_package_from_distro(apt_cache, p),
                "recommended": True,
                "support": _pkg_get_support(apt_cache, p),
                "runtimepm": _is_runtimepm_supported(apt_cache, p, alias),
                "open_preferred": _is_open_preferred(apt_cache, p),
            }

    return packages


def _gpu_driver_packages(
    apt_cache: apt_pkg.Cache, sys_path: Optional[str] = None
) -> Dict[str, Dict[str, Any]]:
    """Get the driver packages which match each GPU.

    system_driver_packages() only remembers one device per package, so it cannot
    tell when a package applies to several GPUs.

    OEM metapackages are ignored, as they apply to a machine and not to a GPU.

    Return a sysfs path → {'modalias': 'pci:...', 'packages': set of names} map.
    """
    gpus: Dict[str, Dict[str, Any]] = {}
    modalias_map = apt_cache_modalias_map(apt_cache)
    for alias, paths in _system_modalias_paths(sys_path).items():
        # PCI base class 03: display controllers
        if not re.match(r"pci:.*bc03sc", alias):
            continue
        names = {
            p.name
            for p in packages_for_modalias(apt_cache, alias, modalias_map=modalias_map)
            if not fnmatch.fnmatch(p.name, "oem-*-meta")
        }
        for path in paths:
            gpus[path] = {"modalias": alias, "packages": names}
    return gpus


def system_device_drivers(
    apt_cache: Optional[apt_pkg.Cache] = None,
    sys_path: Optional[str] = None,
    freeonly: bool = False,
) -> Dict[str, DeviceInfo]:
    """Get by-device driver packages that are available for the system.

    This calls system_modaliases() to determine the system's hardware and then
    queries apt about which packages provide drivers for each of those. It also
    adds available packages from detect_plugin_packages(), using the name of
    the detction plugin as device name.

    If you already have an apt_pkg.Cache() object, you should pass it as an
    argument for efficiency. If not given, this function creates a temporary
    one by itself.

    If freeonly is set to True, only free packages (from main and universe) are
    considered

    Return a dictionary which maps devices to available drivers:

      device_name →  {'modalias': 'pci:...', <device info>,
                      'drivers': {'pkgname': {<driver package info>}}

    A key (device name) is either the sysfs path (for drivers detected through
    modaliases) or the detect plugin name (without the full path).

    Available keys in <device info>:
      'modalias':    Modalias for the device that needs this driver (not for
                     drivers from detect plugins)
      'vendor':      Human readable vendor name, if available.
      'model':       Human readable product name, if available.
      'drivers':     Driver package map for this device, see below. Installing any
                     of the drivers in that map will make this particular
                     device work. The keys are the package names of the driver
                     packages; note that this can be an already installed
                     default package such as xserver-xorg-video-nouveau which
                     provides a free alternative to the proprietary NVidia
                     driver; these will have the 'builtin' flag set.
      'manual_install':
                     None of the driver packages are installed, but the kernel
                     module that it provides is available; this usually means
                     that the user manually installed the driver from upstream.

    Aavailable keys in <driver package info>:
      'builtin':     The package is shipped by default in Ubuntu and MUST
                     NOT be uninstalled. This usually applies to free
                     drivers like xserver-xorg-video-nouveau.
      'free':        Boolean flag whether driver is free, i. e. in the "main"
                     or "universe" component.
      'from_distro': Boolean flag whether the driver is shipped by the distro;
                     if not, it comes from a (potentially less tested/trusted)
                     third party source.
      'recommended': Some drivers (nvidia, fglrx) come in multiple variants and
                     versions; these have this flag, where exactly one has
                     recommended == True, and all others False.
      'support':     Value of the package's apt "Support" field ("PB", "NFB",
                     "LTSB" or "Legacy"), or None if it declares none.
      'open_preferred': Boolean flag whether the "open" kernel module variant
                     is preferred over the closed one for this package, per
                     _is_open_preferred().
    """
    result: Dict[str, DeviceInfo] = {}
    if not apt_cache:
        try:
            apt_cache = apt_pkg.Cache(None)
        except Exception as ex:
            logging.error(ex)
            return {}

    # copy the system_driver_packages() structure into the by-device structure
    for pkg, pkginfo in system_driver_packages(
        apt_cache, sys_path, freeonly=freeonly
    ).items():
        if "syspath" in pkginfo:
            device_name = pkginfo["syspath"]
        elif "midr_syspath" in pkginfo:
            device_name = pkginfo["midr_syspath"]
        else:
            device_name = pkginfo["plugin"]
        result.setdefault(device_name, {})
        for opt_key in ("modalias", "midr", "vendor", "model"):
            if opt_key in pkginfo:
                result[device_name][opt_key] = pkginfo[opt_key]  # type: ignore[index, literal-required]
        drivers = result[device_name].setdefault("drivers", {})
        drivers[pkg] = {"free": pkginfo["free"], "from_distro": pkginfo["from_distro"]}
        if "recommended" in pkginfo:
            drivers[pkg]["recommended"] = pkginfo["recommended"]
        if "support" in pkginfo:
            drivers[pkg]["support"] = pkginfo["support"]
        if "open_preferred" in pkginfo:
            drivers[pkg]["open_preferred"] = pkginfo["open_preferred"]

    # A driver package can apply to several GPUs, but system_driver_packages()
    # only assigns it to one of them; add it to the others as well (LP: #2194250)
    gpus = _gpu_driver_packages(apt_cache, sys_path)
    known_drivers = {
        pkg: (path, pkginfo)
        for path, info in result.items()
        if path in gpus
        for pkg, pkginfo in info["drivers"].items()
    }
    for path, gpu in gpus.items():
        for pkg, (known_path, pkginfo) in known_drivers.items():
            if path == known_path or pkg not in gpu["packages"]:
                continue
            if path not in result:
                result[path] = {"modalias": gpu["modalias"], "drivers": {}}
                vendor, model = _get_db_name(path, gpu["modalias"])
                if vendor is not None:
                    result[path]["vendor"] = vendor
                if model is not None:
                    result[path]["model"] = model
            result[path]["drivers"][pkg] = pkginfo.copy()

    # now determine the manual_install device flag: this is true iff all driver
    # packages are "manually installed"
    for driver, info in result.items():
        for pkg in info["drivers"]:
            if not _is_manual_install(apt_cache, apt_cache[pkg]):
                break
        else:
            info["manual_install"] = True

    # add OS builtin free alternatives to proprietary drivers
    _add_builtins(result)

    return result


def get_installed_packages_by_glob(
    apt_cache: apt_pkg.Cache, glob_pattern: str
) -> List[str]:
    """Query apt-cache for installed packages matching a specific glob pattern.

    Args:
        apt_cache: The apt cache object
        glob_pattern: Glob pattern to match package names (e.g., "nvidia-driver-*")

    Returns:
        List of strings containing the names of all installed packages that match the pattern
    """
    installed_packages = []

    for package in apt_cache.packages:
        package_name = package.name
        if package.current_ver and fnmatch.fnmatch(package_name, glob_pattern):
            installed_packages.append(package_name)

    return sorted(installed_packages)


def get_desktop_package_list(
    apt_cache: apt_pkg.Cache,
    sys_path: Optional[str] = None,
    free_only: bool = False,
    include_oem: bool = True,
    driver_string: str = "",
    include_dkms: bool = False,
) -> List[str]:
    """Return the list of packages that should be installed"""
    # When no driver is explicitly requested, honor the custom configuration
    # (custom_supported_gpus.json): auto_install_filter collapses the nvidia
    # driver alternatives to the pinned series. If the user asked for a specific
    # driver, that choice is respected by the driver_string path instead.
    packages = system_driver_packages(
        apt_cache,
        sys_path,
        freeonly=free_only,
        include_oem=include_oem,
    )

    to_install = auto_install_filter(
        apt_cache, include_dkms, packages, driver_string, get_recommended=False
    )
    if not to_install:
        logging.debug("No drivers found for installation.")
        return to_install

    return to_install


def nvidia_desktop_pre_installation_hook(to_install: List[str]) -> None:
    """Applies changes that need to happen before installing the NVIDIA drivers"""

    # Enable KMS if nvidia >= 470
    for package_name in to_install:
        nvidia_info = NvidiaPkgNameInfo(package_name)
        if nvidia_info.get_major_version() >= 470:
            set_nvidia_kms(True)
            return


def nvidia_desktop_post_installation_hook() -> None:
    # If we are dealing with NVIDIA PRIME, and runtimepm
    # is supported, enable it
    if os.path.isfile("/run/nvidia_runtimepm_supported"):
        logging.debug("Trying to select the on-demand PRIME profile")
        try:
            subprocess.call(["/usr/bin/prime-select", "on-demand"])
        except FileNotFoundError:
            pass

        # Create the override file for gpu-manager
        with open("/etc/u-d-c-nvidia-runtimepm-override", "w") as f:
            f.write("# File created by ubuntu-drivers\n")


class _GpgpuDriver(object):
    def __init__(
        self, vendor: Optional[str] = None, flavour: Optional[str] = None
    ) -> None:
        self._vendors_whitelist = ("nvidia",)
        self.vendor = vendor
        self.flavour = flavour

    def is_valid(self) -> bool:
        if self.vendor:
            # Filter the allowed vendors
            if not fnmatch.filter(self._vendors_whitelist, self.vendor):
                return False
        return not (not self.vendor and not self.flavour)


def _process_driver_string(string: str) -> _GpgpuDriver:
    """Returns a _GpgpuDriver object"""
    driver = _GpgpuDriver()

    # Check for metapackage-style names like nvidia-driver-535, nvidia-driver-535-server, etc.
    metapackage_pattern = re.compile("nvidia-driver-([0-9]+)(.*)")
    metapackage_match = metapackage_pattern.match(string)

    if metapackage_match:
        driver.vendor = "nvidia"
        driver.flavour = "%s%s" % (
            metapackage_match.group(1),
            metapackage_match.group(2),
        )
        return driver

    full_pattern = re.compile("(.+):([0-9]+)(.*)")
    vendor_only_pattern = re.compile("([a-z]+)")
    series_only_pattern = re.compile("([0-9]+)(.*)")

    full_match = full_pattern.match(string)
    vendor_match = vendor_only_pattern.match(string)
    series_match = series_only_pattern.match(string)

    if full_match:
        driver.vendor = full_match.group(1)
        driver.flavour = "%s%s" % (full_match.group(2), full_match.group(3))
    elif vendor_match:
        driver.vendor = string
    elif series_match:
        driver.flavour = "%s%s" % (series_match.group(1), series_match.group(2))

    return driver


def _sort_packages_by_preference(
    packages: Dict[str, PackageInfo], gpgpu: bool = False
) -> List[Tuple[str, PackageInfo]]:
    """
    Sort packages by preference based on desktop or GPGPU mode.

    Args:
        packages: Dict of package candidates to sort.
            Typically originates from system_driver_packages() or system_gpgpu_driver_packages(),
            and is filtered depending on the mode (desktop vs gpgpu) and user preferences.
        gpgpu: Boolean flag indicating whether to use GPGPU (server) sorting preferences.

    Returns:
        List of (package_name, package_info) tuples sorted by preference (most preferred first).
    """
    comparator = _cmp_gfx_alternatives_gpgpu if gpgpu else _cmp_gfx_alternatives
    return sorted(
        packages.items(),
        key=cmp_to_key(lambda left, right: comparator(left[0], right[0])),
        reverse=True,
    )


def _get_nvidia_utils_package(
    cache: apt_pkg.Cache, depcache: apt_pkg.DepCache, pkg_name: str
) -> Optional[str]:
    nvidia_info = NvidiaPkgNameInfo(pkg_name)
    if not nvidia_info.is_valid or nvidia_info.has_obsolete_name_scheme():
        return None

    flavour = nvidia_info.get_flavour().removesuffix("-open")
    utils = f"nvidia-utils-{flavour}"
    if utils in cache:
        candidate = depcache.get_candidate_ver(cache[utils])
        if candidate and candidate.arch in ("all", get_apt_arch()):
            return utils
    return None


def _build_installation_list(
    cache: apt_pkg.Cache,
    sorted_packages: List[Tuple[str, PackageInfo]],
    include_dkms: bool,
    gpgpu: bool = False,
    filter_installed: bool = True,
    skip_runtimepm_marker: bool = False,
) -> List[str]:
    """
    Build the list of packages to install including metapackages and modules.

    Args:
        cache: The apt cache object used to check installed packages.
        sorted_packages: List of (package_name, package_info) tuples sorted by preference.
        include_dkms: Boolean indicating whether to include DKMS packages.
        gpgpu: Boolean flag indicating whether to use GPGPU (server) mode.
        filter_installed: Boolean, if False, currently-installed metapackages
            and modules packages no longer short-circuit the loop, so the
            returned list reflects the complete install set rather than only
            what is not yet installed. With filter_installed=False, the
            modules/lrm-meta "already installed" check below no longer
            prevents driver_found from being set, so the loop still stops at
            the first resolved driver (aside from hwe- metas).
        skip_runtimepm_marker: Boolean, if True, skip creating
            /run/nvidia_runtimepm_supported

    Returns:
        List of package names to install including metapackages and module packages.
    """
    depcache = apt_pkg.DepCache(cache)
    to_install: List[str] = []

    driver_found: bool = False
    for p, pkg_info in sorted_packages:
        # in the past, as soon as the driver was found the loop would break
        # but we want the loop to continue to run to make sure we also get hwe- metas,
        # for example.
        logging.debug("Processing package: " + str(p))
        if not p.startswith("hwe-") and driver_found:
            continue

        if not gpgpu and not skip_runtimepm_marker:
            candidate_ver = depcache.get_candidate_ver(cache[p])
            records = apt_pkg.PackageRecords(cache)
            records.lookup(candidate_ver.file_list[0])
            # See if runtimepm is supported
            if records["runtimepm"]:
                # Create a file for nvidia-prime
                try:
                    pm_fd = open("/run/nvidia_runtimepm_supported", "w")
                    pm_fd.write("\n")
                    pm_fd.close()
                except PermissionError:
                    # No need to error out here, since package
                    # installation will fail
                    pass

        candidate = pkg_info.get("metapackage")
        # Do not add more than one nvidia-driver-* (or associated packages) to to_install
        if p.startswith("nvidia-driver-"):
            if any(pkg.startswith("nvidia-driver-") for pkg in to_install):
                continue

        utils = _get_nvidia_utils_package(cache, depcache, p) if gpgpu else None
        if candidate:
            if filter_installed and cache[candidate].current_ver:
                to_install = [utils] if utils else []
                driver_found = True
                continue
            else:
                to_install.append(p)
                to_install.append(candidate)
        else:
            logging.debug("No candidate metapackage found for " + str(p))
            to_install.append(p)

        logging.debug("Candidate: " + str(candidate))
        # Add the matching linux modules package
        modules_package = get_linux_modules_metapackage(cache, p)
        logging.debug(modules_package)
        if modules_package and not (
            filter_installed and cache[modules_package].current_ver
        ):
            if not include_dkms and "dkms" in modules_package:
                if p in to_install:
                    to_install.remove(p)
                if candidate in to_install:
                    to_install.remove(candidate)
                continue
            # Only remove the base package if using --gpgpu
            if p in to_install and gpgpu:
                to_install.remove(p)
            to_install.append(modules_package)

            lrm_meta = get_userspace_lrm_meta(cache, p)
            if lrm_meta and not (filter_installed and cache[lrm_meta].current_ver):
                # Add the lrm meta and drop the non lrm one
                to_install.append(lrm_meta)
                if p in to_install and gpgpu:
                    to_install.remove(p)
            driver_found = True

        if utils and utils not in to_install:
            to_install.append(utils)

    return to_install


def _remove_already_installed(
    cache: Optional[apt_pkg.Cache], packages: List[str]
) -> List[str]:
    """
    Filter out packages that are already installed.

    Args:
        cache: The apt cache object used to check installed packages.
        packages: List of package names to filter.

    Returns:
        List of package names that are not yet installed.
    """
    filtered = []
    for p in sorted(packages, reverse=True):
        if cache and cache[p].current_ver:
            logging.debug("Removing already-installed package from to_install: " + p)
        else:
            filtered.append(p)
    return filtered


def already_installed_filter(
    cache: Optional[apt_pkg.Cache],
    packages: Dict[str, PackageInfo],
    include_dkms: bool,
    gpgpu: bool = False,
    filter_installed: bool = True,
    skip_runtimepm_marker: bool = False,
) -> List[str]:
    """
    Sort driver branch to install according to preference, then select
    most appropriate modules package and filter out already installed packages.

    Args:
        cache: The apt cache object used to check installed packages.
        packages: Dict of package candidates to consider for installation.
            Typically originates from system_driver_packages() or system_gpgpu_driver_packages(),
            and is filtered depending on the mode (desktop vs gpgpu) and user preferences.
        include_dkms: Boolean indicating whether to include DKMS packages.
        gpgpu: Boolean flag indicating whether to use GPGPU (server) sorting preferences.
        filter_installed: Boolean, if False, the returned list is the
            complete install set rather than only the subset not yet
            installed.
        skip_runtimepm_marker: Boolean, if True, suppress side effects of computing
            the install set.

    Takes a list of packages of this format:
    {'modalias': 'pci:v000010DEd000010C3sv00003842sd00002670bc03sc03i00',
     'syspath': '/tmp/umockdev.8CRPA3/sys/devices/graphics', 'free': False,
     'from_distro': False, 'support': None, 'open_preferred': False,
     'vendor': 'NVIDIA Corporation', 'model': 'GT218 [GeForce 8400 GS Rev. 3]',
     'metapackage': 'nvidia-headless-no-dkms-410', 'recommended': True}
    checks to see if the requested packages are already installed, then filters
    them out if so.

    Returns:
        A simplified list of just the package names for apt to install, of the form:
        ['nvidia-driver-410', 'nvidia-headless-no-dkms-410']
    """

    # If there's no apt cache, there's no way to check what
    # is already installed - so don't filter anything down.
    # (aside from non-coinstallable nvidia-driver-* packages)
    if not cache:
        to_install: List[str] = []
        sorted_packages = _sort_packages_by_preference(packages, gpgpu)
        for p, _ in sorted_packages:
            # Do not add more than one nvidia-driver-* (or associated packages) to to_install
            if p.startswith("nvidia-driver-"):
                if any(pkg.startswith("nvidia-driver-") for pkg in to_install):
                    continue
            to_install.append(p)
        return to_install

    # Step 1: Sort packages by preference
    sorted_packages = _sort_packages_by_preference(packages, gpgpu)

    # Step 2: Build the installation list with metapackages and modules
    to_install = _build_installation_list(
        cache,
        sorted_packages,
        include_dkms,
        gpgpu,
        filter_installed,
        skip_runtimepm_marker,
    )

    # Step 3: Filter out already installed packages
    if filter_installed:
        to_install = _remove_already_installed(cache, to_install)

    logging.debug("to_install_final:  " + str(to_install))
    return to_install


def gpgpu_install_filter(
    cache: Optional[apt_pkg.Cache],
    include_dkms: bool,
    packages: Dict[str, PackageInfo],
    drivers_str: str,
    get_recommended: bool = True,
    gpgpu: bool = True,
    filter_installed: bool = True,
    skip_runtimepm_marker: bool = False,
) -> List[str]:
    drivers: List[_GpgpuDriver] = []
    allow: List[str] = []
    result: Dict[str, PackageInfo] = {}
    """
    Sort driver branch to install according to preference, then select
    most appropriate modules package and filter out already installed packages.

    Args:
        cache: The apt cache object used to check installed packages.
        include_dkms: Boolean indicating whether to include DKMS packages.
        packages: Dict of package candidates to consider for installation.
            Typically originates from system_driver_packages() or system_gpgpu_driver_packages(),
            and is filtered depending on the mode (desktop vs gpgpu) and user preferences.
        drivers_str: String specifying driver(s) and version(s) to filter for.
        get_recommended: Boolean, if True only recommended packages are considered.
        gpgpu: Boolean flag indicating whether to use GPGPU (server) sorting preferences.
        filter_installed: Boolean, if False, the returned list is the
            complete install set rather than only the subset not yet
            installed.
        skip_runtimepm_marker: Boolean, if True, suppress side effects of computing
            the install set.

    Returns:
        A list of drivers to be installed, of the form
        ['nvidia-driver-410', 'nvidia-headless-no-dkms-410']

    Ubuntu-drivers syntax

    ubuntu-drivers autoinstall --gpgpu [[driver:]version]
    ubuntu-drivers autoinstall --gpgpu driver[:version][,driver[:version]]

    If no version is specified, gives the “current” supported version for the GPU in question.

    Examples:
        ubuntu-drivers autoinstall --gpgpu
        ubuntu-drivers autoinstall --gpgpu 390
        ubuntu-drivers autoinstall --gpgpu nvidia:390

    Today this is only nvidia.  In the future there may be amdgpu-pro.
    Possible syntax, to be confirmed only once there are driver packages that could use it:
        ubuntu-drivers autoinstall --gpgpu nvidia:390,amdgpu
        ubuntu-drivers autoinstall --gpgpu amdgpu:version
    """
    if not packages:
        return list(result.keys())

    if drivers_str:
        # Just one driver
        # e.g. --gpgpu 390
        #      --gpgpu nvidia:390
        #      --gpgpu nvidia-driver-535-server
        #
        # Or Multiple drivers
        # e.g. --gpgpu nvidia:390,amdgpu
        for item in drivers_str.split(","):
            driver = _process_driver_string(item)
            if driver and driver.is_valid():
                drivers.append(driver)
    else:
        # No args, just --gpgpu
        driver = _GpgpuDriver()
        drivers.append(driver)

    if len(drivers) < 1:
        return []

    # If the vendor is not specified, we assume it's nvidia
    it = 0
    for driver in drivers:
        if not driver.vendor:
            drivers[it].vendor = "nvidia"
        it += 1

    # Do not allow installing multiple versions of the nvidia driver
    it = 0
    vendors_temp: List[str] = []
    for driver in drivers:
        vendor = driver.vendor
        if vendor in vendors_temp:
            # TODO: raise error here
            logging.debug("Multiple nvidia versions passed at the same time")
            return []
        if vendor is not None:
            vendors_temp.append(vendor)
        it += 1

    # If the flavour is not specified, we assume it's nvidia,
    # and we install the newest driver
    it = 0
    for driver in drivers:
        if not driver.flavour and not driver.vendor:
            drivers[it].vendor = "nvidia"
        it += 1

    # Filter the packages
    # any package which matches any of those globs will be accepted
    for driver in drivers:
        if driver.flavour:
            pattern = "%s*%s" % (driver.vendor, driver.flavour)
        else:
            pattern = "%s*" % (driver.vendor)
        allow.extend(fnmatch.filter(packages, pattern))
        # print(allow)

    # FIXME: if no flavour is specified, pick the recommended driver ?
    # print('packages: %s' % packages)
    for p in allow:
        # If the version was specified, we override the recommended attribute
        for driver in drivers:
            if p.__contains__(driver.vendor):
                if driver.flavour:
                    # print('Found "%s" flavour in %s' % (driver.flavour, packages[p]))
                    result[p] = packages[p]
                else:
                    # print('before recommended: %s' % packages[p])
                    if get_recommended:
                        if packages[p].get("recommended"):
                            result[p] = packages[p]
                    else:
                        result[p] = packages[p]
                        # print('Found "recommended" flavour in %s' % (packages[p]))
                break

    # Honor the "Prefer-Variant: Open" packaging preference: when an explicit
    # flavour was requested without an explicit variant suffix (e.g.
    # "nvidia:595"), the flavour glob only matches the closed metapackage
    # (nvidia-driver-595) and never the "-open" one. If the matched metapackage
    # prefers the open variant and an "-open" counterpart exists, install that
    # instead so the packaging preference is respected.
    for p in list(result.keys()):
        if not p.startswith("nvidia-driver-") or p.endswith("-open"):
            continue
        open_name = "%s-open" % p
        if open_name in packages and packages[p].get("open_preferred"):
            logging.debug(
                "gpgpu_install_filter: %s prefers open variant, "
                "selecting %s instead",
                p,
                open_name,
            )
            del result[p]
            result[open_name] = packages[open_name]

    return already_installed_filter(
        cache, result, include_dkms, gpgpu, filter_installed, skip_runtimepm_marker
    )


def auto_install_filter(
    cache: Optional[apt_pkg.Cache],
    include_dkms: bool,
    packages: Dict[str, PackageInfo],
    drivers_str: str = "",
    get_recommended: bool = True,
    gpgpu: bool = False,
    filter_installed: bool = True,
    skip_runtimepm_marker: bool = False,
) -> List[str]:
    """
    Get packages which are appropriate for automatic installation.

    Args:
        cache: The apt cache object used to check installed packages.
        include_dkms: Boolean indicating whether to include DKMS packages.
        packages: Dict of package candidates to consider for installation.
            Typically originates from system_driver_packages() or system_gpgpu_driver_packages(),
            and is filtered depending on the mode (desktop vs gpgpu) and user preferences.
        drivers_str: String specifying driver(s) and version(s) to filter for (optional).
        get_recommended: Boolean, if True only recommended packages are considered.
        gpgpu: Boolean flag indicating whether to use GPGPU (server) sorting preferences.
        filter_installed: Boolean, if False, the returned list is the
            complete install set rather than only the subset not yet
            installed.
        skip_runtimepm_marker: Boolean, if True, suppress side effects of computing
            the install set.

    Returns:
        The subset of the given list of packages which are appropriate for
        automatic installation by the installer as a list. This applies to e.g. the Broadcom
        Wifi driver (as there is no alternative), but not to the FGLRX proprietary
        graphics driver (as the free driver works well and FGLRX does not provide
        KMS).
    """
    # any package which matches any of those globs will be accepted
    whitelist = [
        "bcmwl*",
        "pvr-omap*",
        "virtualbox-guest*",
        "nvidia-*",
        "open-vm-tools*",
        "hwe-*-meta",
        "oem-*-meta",
        "broadcom-sta-dkms",
    ]

    # If users specify a driver, use gpgpu_install_filter()
    if drivers_str:
        results = gpgpu_install_filter(
            cache,
            include_dkms,
            packages,
            drivers_str,
            True,
            gpgpu,
            filter_installed=filter_installed,
            skip_runtimepm_marker=skip_runtimepm_marker,
        )
        return results

    allow = []
    for pattern in whitelist:
        allow.extend(fnmatch.filter(packages, pattern))

    # If a custom configuration (custom_supported_gpus.json) pins a specific
    # NVIDIA driver series, collapse the nvidia-driver-* alternatives to the
    # pinned series so it is the one installed. Packages that are not
    # nvidia-driver-* alternatives (e.g. the pinned driver's metapackages or
    # unrelated drivers) are kept.
    pinned_drivers = [p for p in allow if packages[p].get("is_custom_pinned_driver")]
    if pinned_drivers:
        allow = [
            p
            for p in allow
            if not p.startswith("nvidia-driver-") or p in pinned_drivers
        ]

    result = {}
    for p in allow:
        if get_recommended:
            if "recommended" not in packages[p] or packages[p]["recommended"]:
                result[p] = packages[p]
        else:
            result[p] = packages[p]
    return already_installed_filter(
        cache, result, include_dkms, gpgpu, filter_installed, skip_runtimepm_marker
    )


def detect_plugin_packages(
    apt_cache: Optional[apt_pkg.Cache] = None,
) -> Dict[str, List[str]]:
    """Get driver packages from custom detection plugins.

    Some driver packages cannot be identified by modaliases, but need some
    custom code for determining whether they apply to the system. Read all *.py
    files in /usr/share/ubuntu-drivers-common/detect/ or
    $UBUNTU_DRIVERS_DETECT_DIR and call detect(apt_cache) on them. Filter the
    returned lists for packages which are available for installation, and
    return the joined results.

    If you already have an existing apt_pkg.Cache() object, you can pass it as an
    argument for efficiency.

    Return pluginname -> [package, ...] map.
    """
    packages: Dict[str, List[str]] = {}
    plugindir = os.environ.get(
        "UBUNTU_DRIVERS_DETECT_DIR", "/usr/share/ubuntu-drivers-common/detect/"
    )
    if not os.path.isdir(plugindir):
        logging.debug("Custom detection plugin directory %s does not exist", plugindir)
        return packages

    if apt_cache is None:
        try:
            apt_cache = apt_pkg.Cache(None)
        except Exception as ex:
            logging.error(ex)
            return {}

    for fname in os.listdir(plugindir):
        if not fname.endswith(".py"):
            continue
        plugin = os.path.join(plugindir, fname)
        logging.debug("Loading custom detection plugin %s", plugin)

        symb: Dict[str, Any] = {}
        with open(plugin) as f:
            try:
                exec(compile(f.read(), plugin, "exec"), symb)
                result = symb["detect"](apt_cache)
                logging.debug("plugin %s return value: %s", plugin, result)
            except Exception:
                logging.exception("plugin %s failed:", plugin)
                continue

            if result is None:
                continue
            if type(result) not in (list, set):
                logging.error(
                    "plugin %s returned a bad type %s (must be list or set)",
                    plugin,
                    type(result),
                )
                continue

            for pkg in result:
                try:
                    package = apt_cache[pkg]
                    if _check_video_abi_compat(apt_cache, package):
                        packages.setdefault(fname, []).append(pkg)
                except KeyError:
                    logging.debug(
                        "Ignoring unavailable package %s from plugin %s", pkg, plugin
                    )

    return packages


def _pkg_support_from_cache(x: str) -> Optional[str]:
    """Look up driver package and return their support level"""
    if lookup_cache.get(x):
        return lookup_cache.get(x).get("support")
    return None


def _pkg_open_preferred_from_cache(x: str) -> bool:
    """Look up driver and return if open package is preferred"""
    if lookup_cache.get(x):
        return lookup_cache.get(x).get("open_preferred")
    return False


def _get_fit_level(x: str) -> int:
    """decide how well the package fits desktop environment"""

    # for desktop non-server packages are preferred to -server ones
    # if a package preferes open variants, these come on top

    if _pkg_open_preferred_from_cache(x):
        if re.search(r"(\d{3})-open$", x):
            return 3

        if re.search(r"(\d{3})$", x):
            return 2

        if re.search(r"(\d{3})-server-open$", x):
            return 1

        if re.search(r"(\d{3})-server$", x):
            return 0
    else:
        if re.search(r"(\d{3})$", x):
            return 3

        if re.search(r"(\d{3})-server$", x):
            return 2

        if re.search(r"(\d{3})-open$", x):
            return 1

        if re.search(r"(\d{3})-server-open$", x):
            return 0
    return 0


def _get_fit_level_gpgpu(x: str) -> int:
    """decide how well the package fits server environment"""

    # for server environment -server packages are preferred to non-server ones
    # if a package preferes open variants, these come on top

    if _pkg_open_preferred_from_cache(x):
        if re.search(r"(\d{3})-server-open$", x):
            return 3

        if re.search(r"(\d{3})-server$", x):
            return 2

        if re.search(r"(\d{3})-open$", x):
            return 1

        if re.search(r"(\d{3})$", x):
            return 0
    else:
        if re.search(r"(\d{3})-server$", x):
            return 3

        if re.search(r"(\d{3})$", x):
            return 2

        if re.search(r"(\d{3})-server-open$", x):
            return 1

        if re.search(r"(\d{3})-open$", x):
            return 0
    return 0


def _cmp_gfx_alternatives(x: str, y: str) -> int:
    """Compare two graphics driver names in terms of preference. (desktop)

    -open by default sorts after non-open, unless a driver preferes open variant
    -server always sorts after non-server.
    LTSB (Long Term Support Branch) always sorts before NFB (New Feature Branch).
    Legacy always sorts before Beta.
    """

    if x.startswith("nvidia-") and y.startswith("nvidia-"):
        if _get_fit_level(x) > _get_fit_level(y):
            return 1
        if _get_fit_level(x) < _get_fit_level(y):
            return -1

        preferred_support = ["PB", "LTSB"]

        x_score = 0
        y_score = 0

        x_support = _pkg_support_from_cache(x)
        y_support = _pkg_support_from_cache(y)

        if x_support in preferred_support:
            x_score += 100

        if y_support in preferred_support:
            y_score += 100

        if x > y:
            x_score += 1
        elif x < y:
            y_score += 1

        if (x_score >= 100) or (y_score >= 100):
            if x_score > y_score:
                return 1
            elif x_score < y_score:
                return -1

        if _pkg_support_from_cache(x) == "PB" and _pkg_support_from_cache(y) != "PB":
            return 1
        if _pkg_support_from_cache(x) != "PB" and _pkg_support_from_cache(y) == "PB":
            return -1
        if (
            _pkg_support_from_cache(x) == "LTSB"
            and _pkg_support_from_cache(y) != "LTSB"
        ):
            return 1
        if (
            _pkg_support_from_cache(x) != "LTSB"
            and _pkg_support_from_cache(y) == "LTSB"
        ):
            return -1
        if _pkg_support_from_cache(x) == "NFB" and _pkg_support_from_cache(y) != "NFB":
            return -1
        if _pkg_support_from_cache(x) != "NFB" and _pkg_support_from_cache(y) == "NFB":
            return 1
        if (
            _pkg_support_from_cache(x) == "Legacy"
            and _pkg_support_from_cache(y) != "Legacy"
        ):
            return -1
        if (
            _pkg_support_from_cache(x) != "Legacy"
            and _pkg_support_from_cache(y) == "Legacy"
        ):
            return 1
        if (
            _pkg_support_from_cache(x) == "Beta"
            and _pkg_support_from_cache(y) != "Beta"
        ):
            return -1
        if (
            _pkg_support_from_cache(x) != "Beta"
            and _pkg_support_from_cache(y) == "Beta"
        ):
            return 1

    if x < y:
        return -1
    if x > y:
        return 1
    assert x == y
    return 0


def _cmp_gfx_alternatives_gpgpu(x: str, y: str) -> int:
    """Compare two graphics driver names in terms of preference. (server)

    -open by default sorts after non-open, unless a driver preferes open variant
    -server always sorts before non-server.
    non server package always sorts after server package
    LTSB (Long Term Support Branch) always sorts before NFB (New Feature Branch).
    Legacy always sorts before Beta.
    """

    if x.startswith("nvidia-") and y.startswith("nvidia-"):
        if _get_fit_level_gpgpu(x) > _get_fit_level_gpgpu(y):
            return 1
        if _get_fit_level_gpgpu(x) < _get_fit_level_gpgpu(y):
            return -1

        if _pkg_support_from_cache(x) == "PB" and _pkg_support_from_cache(y) != "PB":
            return 1
        if _pkg_support_from_cache(x) != "PB" and _pkg_support_from_cache(y) == "PB":
            return -1
        if (
            _pkg_support_from_cache(x) == "LTSB"
            and _pkg_support_from_cache(y) != "LTSB"
        ):
            return 1
        if (
            _pkg_support_from_cache(x) != "LTSB"
            and _pkg_support_from_cache(y) == "LTSB"
        ):
            return -1
        if (
            _pkg_support_from_cache(x) == "Legacy"
            and _pkg_support_from_cache(y) != "Legacy"
        ):
            return -1
        if (
            _pkg_support_from_cache(x) != "Legacy"
            and _pkg_support_from_cache(y) == "Legacy"
        ):
            return 1
        if _pkg_support_from_cache(x) == "NFB" and _pkg_support_from_cache(y) != "NFB":
            return -1
        if _pkg_support_from_cache(x) != "NFB" and _pkg_support_from_cache(y) == "NFB":
            return 1
        if (
            _pkg_support_from_cache(x) == "Beta"
            and _pkg_support_from_cache(y) != "Beta"
        ):
            return -1
        if (
            _pkg_support_from_cache(x) != "Beta"
            and _pkg_support_from_cache(y) == "Beta"
        ):
            return 1

    if x < y:
        return -1
    if x > y:
        return 1
    assert x == y
    return 0


def _add_builtins(drivers: Dict[str, DeviceInfo]) -> None:
    """Add builtin driver alternatives"""

    for device, info in drivers.items():
        for pkg in info["drivers"]:
            # Nouveau is still not good enough, keep recommending the
            # proprietary driver
            if pkg.startswith("nvidia"):
                info["drivers"]["xserver-xorg-video-nouveau"] = {
                    "free": True,
                    "builtin": True,
                    "from_distro": True,
                    "recommended": False,
                }
                break

            # These days the free driver is working well enough, so recommend
            # it
            if pkg.startswith("fglrx"):
                for d in info["drivers"]:
                    info["drivers"][d]["recommended"] = False
                info["drivers"]["xserver-xorg-video-ati"] = {
                    "free": True,
                    "builtin": True,
                    "from_distro": True,
                    "recommended": True,
                }
                break


def get_linux_headers(apt_cache: apt_pkg.Cache) -> str:
    """Return the linux headers for the system's kernel"""
    kernel_detection = kerneldetection.KernelDetection(apt_cache)
    return kernel_detection.get_linux_headers_metapackage()


def get_linux_image(apt_cache: apt_pkg.Cache) -> str:
    """Return the linux image for the system's kernel"""
    kernel_detection = kerneldetection.KernelDetection(apt_cache)
    return kernel_detection.get_linux_image_metapackage()


def get_linux_version(apt_cache: apt_pkg.Cache) -> Optional[str]:
    """Return the linux image for the system's kernel"""
    kernel_detection = kerneldetection.KernelDetection(apt_cache)
    return kernel_detection.get_linux_version()


def get_linux(apt_cache: apt_pkg.Cache) -> str:
    """Return the linux metapackage for the system's kernel"""
    kernel_detection = kerneldetection.KernelDetection(apt_cache)
    return kernel_detection.get_linux_metapackage()


def get_linux_image_from_meta(apt_cache, pkg: str) -> Optional[str]:  # type: ignore[no-untyped-def]
    depcache = apt_pkg.DepCache(apt_cache)

    try:
        candidate = depcache.get_candidate_ver(apt_cache[pkg])
    except KeyError:
        logging.debug("No candidate for %s found" % pkg)
        return None

    try:
        for dep_list in candidate.depends_list_str.get("Depends"):
            for dep_name, dep_ver, dep_op in dep_list:
                if dep_name.startswith("linux-image-"):
                    return dep_name
    except (KeyError, TypeError):
        logging.debug("Could not check dependencies for %s package" % (pkg))
    # if apt_cache[pkg].candidate:
    #     record = apt_cache[pkg].candidate.record

    # try:
    #     deps = record['Depends']
    # except KeyError:
    #     return None

    # deps_list = deps.strip().split(', ')
    # for dep in deps_list:
    #     if dep.startswith('linux-image-'):
    #         return dep

    return None


def get_linux_modules_metapackage(apt_cache, candidate: str) -> Optional[str]:  # type: ignore[no-untyped-def]
    """Return the linux-modules-$driver metapackage for the system's kernel"""
    assert candidate is not None
    metapackage = None
    linux_flavour = ""
    linux_modules_match = ""

    depcache = apt_pkg.DepCache(apt_cache)

    nvidia_info = NvidiaPkgNameInfo(candidate)
    if not nvidia_info.is_valid:
        logging.debug(
            "Non NVIDIA linux-modules packages are not supported at this time: %s. Skipping"
            % candidate
        )
        return metapackage

    if nvidia_info.has_obsolete_name_scheme():
        logging.debug("Legacy driver detected: %s. Skipping." % candidate)
        return metapackage

    linux_image_meta = get_linux_image(apt_cache)
    # Check the actual image package, and find the flavour from there
    linux_image = get_linux_image_from_meta(apt_cache, linux_image_meta)

    if linux_image:
        linux_flavour = linux_image.replace("linux-image-", "")
    else:
        logging.debug("No linux-image can be found for %s. Skipping." % candidate)
        return metapackage

    candidate_flavour = nvidia_info.get_flavour()
    linux_modules_candidate = "linux-modules-nvidia-%s-%s" % (
        candidate_flavour,
        linux_flavour,
    )

    try:
        package = apt_cache[linux_modules_candidate]
        # skip foreign architectures, we usually only want native
        package_candidate = depcache.get_candidate_ver(package)

        if package_candidate and package_candidate.arch in ("all", get_apt_arch()):
            linux_version = get_linux_version(apt_cache)
            linux_modules_abi_candidate = "linux-modules-nvidia-%s-%s" % (
                candidate_flavour,
                linux_version,
            )
            logging.debug(
                "linux_modules_abi_candidate: %s" % (linux_modules_abi_candidate)
            )

            # Let's check if there is a candidate that is specific to
            # our kernel ABI. If not, things will fail.
            abi_specific = apt_cache[linux_modules_abi_candidate]
            # skip foreign architectures, we usually only want native
            abi_specific_candidate = depcache.get_candidate_ver(abi_specific)
            if abi_specific_candidate and abi_specific_candidate.arch in (
                "all",
                get_apt_arch(),
            ):
                logging.debug("Found ABI compatible %s" % (linux_modules_abi_candidate))
                linux_modules_match = linux_modules_candidate
    except KeyError:
        logging.debug('No "%s" can be found.', linux_modules_candidate)
        pass

    # Add an extra layer of paranoia, and check the availability
    # of modules with the correct ABI
    if linux_modules_match:
        # Look for the metapackage in the reverse
        # dependencies
        reverse_deps = [
            dep.parent_pkg.name
            for dep in apt_cache[linux_modules_match].rev_depends_list
            if dep.parent_pkg.name.startswith("linux-modules-nvidia-")
        ]

        pick = ""
        candidate_suffix = get_linux_image(apt_cache).replace("linux-image-", "")
        if candidate_suffix == "virtual":
            candidate_suffix = "generic"
        modules_candidate = "linux-modules-nvidia-%s-%s" % (
            candidate_flavour,
            candidate_suffix,
        )

        for dep in reverse_deps:
            if dep == modules_candidate:
                pick = dep
        if pick:
            metapackage = pick
            return metapackage

    # If no linux-modules-nvidia package is available for the current kernel
    # we should install the relevant DKMS package
    dkms_package = "nvidia-dkms-%s" % candidate_flavour
    logging.debug("Falling back to %s" % (dkms_package))

    try:
        package = apt_cache[dkms_package]
        package_candidate = depcache.get_candidate_ver(package)

        # skip foreign architectures, we usually only want native
        if package_candidate and package_candidate.arch in ("all", get_apt_arch()):
            metapackage = dkms_package
    except KeyError:
        logging.error('No "%s" can be found.', dkms_package)
        pass

    return metapackage


def _load_grub_cfg(grub_cfg_path: str = "/boot/grub/grub.cfg") -> Optional[str]:
    """Load grub configuration file content.

    Args:
        grub_cfg_path: Path to grub.cfg file (default: /boot/grub/grub.cfg)

    Returns:
        String content of grub.cfg, or None if file doesn't exist or can't be read
    """
    try:
        if not os.path.exists(grub_cfg_path):
            logging.debug("Could not read %s in _load_grub_cfg()", grub_cfg_path)
            return None

        with open(grub_cfg_path, "r") as f:
            return f.read()
    except (OSError, IOError) as e:
        logging.debug(f"Error loading grub.cfg: ${e}")
        return None


def _parse_grub_cfg_for_kernel(
    grub_content: Optional[str], entry_num: str
) -> Optional[str]:
    """Parse grub configuration content to find kernel version for given entry.

    Args:
        grub_content: Content of grub.cfg file as string
        entry_num: Entry identifier - either numeric index (as string) or entry ID

    Returns:
        Kernel version string, or None if not found
    """
    if not grub_content:
        return None

    vmlinuz_entry_regex = r"linux\s+.*vmlinuz-([^\s]+)"
    try:
        lines = grub_content.split("\n")
        current_entry = None

        # According to
        # https://www.gnu.org/software/grub/manual/grub/html_node/Simple-configuration.html,
        # grub.cfg may also query off the "id" parameter (a string key).
        # Based off this doc (not using quotes, just space-delimited)
        # and Ubuntu's default (using variable expansion for "--id" and single-quotes),
        # we will parse for space, ', or " as delimiters.
        if not entry_num.isdigit():
            matches = []
            for line in lines:
                if line.strip().startswith("menuentry") and (
                    (" " + entry_num + " ") in line.strip()
                    or ("'" + entry_num + "'") in line.strip()
                    or ('"' + entry_num + '"') in line.strip()
                ):
                    current_entry = line.strip()
                elif line.strip().startswith("linux") and current_entry:
                    # Extract kernel version from linux line
                    match = re.search(vmlinuz_entry_regex, line)
                    if match:
                        matches.append(match.group(1))
                    current_entry = None
            # If there are != 1 matches, we should stop attempting to parse.
            # (unlikely w/ standard Ubuntu configs, since typical menuentry IDs
            # have distinct UUIDs, but theoretically possible if user tinkered
            # enough, which is really out of u-d-c's scope.)
            if len(matches) == 1:
                return matches[0]
            elif len(matches) > 1:
                print(
                    "Could not determine which of the following kernels will boot next: "
                    + str(matches)
                )
                return None
            else:
                print(
                    "Could not determine which kernel will boot next from /boot/grub/grub.cfg"
                )
                return None

        # Walk through each line of grub.cfg and set current_entry when
        # we reach a line starting with "menuentry" to indicate that we are
        # in a menuentry stanza. Once a "linux" line is reached in the stanza,
        # strip the kernel version, append to menu_entries, then reset
        # current_entry to None to denote that we've parsed all relevant data
        # for this menuentry.
        # We make assumptions here that the user hasn't made any esoteric
        # manual modifications to their kernel image names, and that
        # they haven't modified their grub menu in ways that aren't visible to
        # /boot/grub/grub.cfg.
        menu_entries = []
        for line in lines:
            if line.strip().startswith("menuentry"):
                current_entry = line.strip()
            elif line.strip().startswith("linux") and current_entry:
                # Extract kernel version from linux line
                match = re.search(vmlinuz_entry_regex, line)
                if match:
                    menu_entries.append(match.group(1))
                current_entry = None

        # Return the kernel version for the requested entry
        entry_idx = int(entry_num)
        if 0 <= entry_idx < len(menu_entries):
            return menu_entries[entry_idx]

        logging.debug("Could not determine kernel in _parse_grub_cfg_for_kernel()")
        return None
    except (ValueError, IndexError) as e:
        logging.debug(f"Error in _parse_grub_cfg_for_kernel() ${e}")
        return None


def _get_kernel_from_grub_entry(entry_num: str) -> Optional[str]:
    """Convert grub entry number to kernel version by parsing grub.cfg.

    Args:
        entry_num: Entry identifier - either numeric index (as string) or entry ID

    Returns:
        Kernel version string, or None if not found
    """
    grub_content = _load_grub_cfg()
    if grub_content is None:
        return None
    return _parse_grub_cfg_for_kernel(grub_content, entry_num)


def _get_actual_grub_default() -> Optional[str]:
    """Get the actual grub default entry by checking grub configuration"""
    try:
        # Check if GRUB_DEFAULT is set to a specific value
        grub_default_path = "/etc/default/grub"
        if not os.path.exists(grub_default_path):
            logging.debug(
                "Could not read /etc/default/grub in _get_actual_grub_default()"
            )
            return None

        with open(grub_default_path, "r") as f:
            for line in f:
                if line.startswith("GRUB_DEFAULT="):
                    default_val = line.split("=", 1)[1].strip().strip("\"'")

                    if default_val.isdigit():
                        # Numeric entry
                        return _get_kernel_from_grub_entry(default_val)
                    elif default_val == "saved":
                        # Check grubenv for saved entry
                        grubenv_path = "/boot/grub/grubenv"
                        if os.path.exists(grubenv_path):
                            with open(grubenv_path, "r") as f2:
                                for env_line in f2:
                                    if env_line.startswith("saved_entry="):
                                        entry_num = env_line.split("=", 1)[1].strip()
                                        # Handle expandable menus, such as "Advanced options"
                                        # which have the form [menu_id]>[submenu_item_id]
                                        if ">" in entry_num:
                                            entry_num = env_line.split(">", 1)[
                                                1
                                            ].strip()
                                        return _get_kernel_from_grub_entry(entry_num)
                    elif "vmlinuz-" in default_val:
                        # Direct kernel path
                        match = re.search(r"vmlinuz-([^\s]+)", default_val)
                        if match:
                            return match.group(1)
                    else:
                        # String entry
                        return _get_kernel_from_grub_entry(default_val)
                    break

        logging.debug("Could not read /etc/default/grub in _get_actual_grub_default()")
        return None

    except (OSError, IOError) as e:
        logging.debug(f"Error in _get_actual_grub_default() ${e}")
        return None


def _resolve_nvidia_module_path_for_kernel(
    kernel_version: Optional[str],
) -> Optional[str]:
    """Return the path to the NVIDIA kernel module for a given kernel version, if present.

    Asks modinfo which file the "nvidia" module name resolves to for that kernel.
    The modules directory can also hold modules and signature files (nvidia.ko.sig)
    of driver series that are not in use.
    """

    if not kernel_version:
        logging.debug(
            "Kernel not known, giving up on _resolve_nvidia_module_path_for_kernel()"
        )
        return None

    modules_dir = f"/lib/modules/{kernel_version}"
    if not os.path.exists(modules_dir):
        logging.debug(f"Module directory {modules_dir} does not exist")
        return None

    try:
        module_path = subprocess.check_output(
            ["modinfo", "-k", kernel_version, "-n", "nvidia"],
            universal_newlines=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        logging.debug(f"Exception in next boot module path check: {e}")
        module_path = ""

    if module_path:
        return module_path

    logging.debug("_resolve_nvidia_module_path_for_kernel() returned None")
    return None


def check_nvidia_module_status() -> Dict[str, Any]:
    """Check NVIDIA module status and kernel compatibility.

    Returns:
        dict: Contains information about NVIDIA module status:
            - 'loaded': bool - Whether nvidia module is currently loaded
            - 'current_module_path': str or None - Path to current nvidia module
            - 'next_boot_kernel': str or None - Next boot kernel version
            - 'next_boot_module_path': str or None - Path to nvidia module for next boot kernel
            - 'needs_reboot': bool - Whether a reboot is needed
            - 'module_missing': bool - Whether nvidia module is missing for next boot kernel
    """

    result = {
        "loaded": False,
        "current_module_path": None,
        "next_boot_kernel": None,
        "next_boot_module_path": None,
        "needs_reboot": False,
        "module_missing": False,
    }

    # Check if nvidia module is loaded
    try:
        lsmod_output = subprocess.check_output(["lsmod"], universal_newlines=True)
        # Check for exact module name match (first column in lsmod output)
        result["loaded"] = False
        for line in lsmod_output.splitlines():
            # lsmod format: module_name size used_by
            # Split and check first field for exact match
            parts = line.split()
            if parts and parts[0] == "nvidia":
                result["loaded"] = True
                break
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        logging.debug(f"Exception in loaded module check: ${e}")
        pass

    # Get current nvidia module info if loaded
    if result["loaded"]:
        try:
            modinfo_output = subprocess.check_output(
                ["modinfo", "nvidia"], universal_newlines=True
            )
            for line in modinfo_output.splitlines():
                if line.startswith("filename:"):
                    result["current_module_path"] = line.split(":", 1)[1].strip()
                    break
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            logging.debug(f"Exception in module path check: ${e}")
            pass

    result["next_boot_kernel"] = _get_actual_grub_default()

    # If we cannot determine the next boot kernel definitively,
    # don't make any assumptions about module / system state.
    if not result["next_boot_kernel"]:
        result["needs_reboot"] = False
        result["module_missing"] = False
        result["next_boot_module_path"] = None
        return result

    current_kernel = os.uname().release
    result["needs_reboot"] = bool(
        result["next_boot_kernel"] and result["next_boot_kernel"] != current_kernel
    )

    # Always try to resolve the next boot module path (even if kernels match)
    next_path = _resolve_nvidia_module_path_for_kernel(result["next_boot_kernel"])  # type: ignore[arg-type]
    if next_path:
        result["next_boot_module_path"] = next_path
    else:
        result["module_missing"] = True
        # Optional: provide debug context
        result["debug_info"] = {"checked_kernel": result["next_boot_kernel"]}

    return result


def gather_welcome_page_data() -> Dict[str, Any]:
    """Gather data for the welcome page.

    Returns:
        dict: A dictionary containing:
            - cache_error: Error message if cache couldn't be loaded, or None
            - nvidia_drivers: List of installed NVIDIA driver packages
            - oem_packages: List of installed OEM packages
            - nvidia_status: NVIDIA module status dict, or None if not applicable
            - nvidia_status_error: Error message if status check failed, or None
    """
    data: Dict[str, Any] = {
        "cache_error": None,
        "nvidia_drivers": [],
        "oem_packages": [],
        "nvidia_status": None,
        "nvidia_status_error": None,
    }

    # Initialize apt cache
    apt_pkg.init_config()
    apt_pkg.init_system()

    try:
        cache = apt_pkg.Cache(None)
    except Exception as ex:
        data["cache_error"] = str(ex)
        return data

    # Get installed NVIDIA drivers
    data["nvidia_drivers"] = get_installed_packages_by_glob(
        cache, "nvidia-driver-*"
    ) or get_installed_packages_by_glob(cache, "linux-modules-nvidia-*")

    # Get installed OEM meta packages
    data["oem_packages"] = get_installed_packages_by_glob(cache, "oem-*-meta")

    # Check NVIDIA module status if NVIDIA drivers are installed
    if data["nvidia_drivers"]:
        try:
            data["nvidia_status"] = check_nvidia_module_status()
        except Exception as e:
            data["nvidia_status_error"] = str(e)

    return data
