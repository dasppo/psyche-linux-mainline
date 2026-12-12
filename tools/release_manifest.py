#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Create or verify a local boot/rootfs compatibility manifest."""
import argparse
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

import distro_profile
import desktop_profile as desktop_profile_module
from verify_kernel_bundle import verify_manifest


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = 1
DEVICE = "sm8250-xiaomi-psyche"
BOOT_PROTOCOL = "android-header-v2"
DTB = "sm8250-xiaomi-psyche.dtb"
INITRAMFS_SOURCES = (ROOT / "kernel/initramfs/init",)
PACKER_SOURCES = (
    ROOT / "tools/build_mainline_initramfs.sh",
    ROOT / "tools/pack_mainline_boot.sh",
    ROOT / "tools/add_symbols_node.py",
)
CMDLINE = ROOT / "kernel/configs/cmdline.fragment"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def require_object(value, label):
    """Reject a document whose top level is not an object.

    `json.loads` happily returns a list, a number or null; without this guard a
    malformed file reaches `value.get(...)` and escapes as AttributeError, which
    would bypass the `[FAIL]` handling in main() and print a traceback.
    """
    require(isinstance(value, dict), f"{label} must be a JSON object")
    return value


def commit_format(value):
    """A release commit is either absent or a full lowercase SHA-1.

    create() and verify() must apply the same rule, otherwise creation can
    record an identity that the verifier then rejects.
    """
    require(value is None or (isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value)),
            "Userspace commit must be 40 hexadecimal characters")
    return value


def digest_bytes(content):
    return hashlib.sha256(content).hexdigest()


def file_digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def canonical_cmdline():
    lines = [line.strip() for line in CMDLINE.read_text().splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    require(len(lines) == 1, "Boot cmdline must contain exactly one non-comment line")
    return lines[0]


def source_id(paths):
    hasher = hashlib.sha256()
    for path in sorted(set(paths)):
        relative = path.relative_to(ROOT).as_posix().encode()
        content = path.read_bytes()
        hasher.update(len(relative).to_bytes(8, "big"))
        hasher.update(relative)
        hasher.update(len(content).to_bytes(8, "big"))
        hasher.update(content)
    return hasher.hexdigest()


def load_json(path):
    return json.loads(path.read_text())


def plain_name(path):
    name = path.name
    require(name and name not in (".", ".."), f"Artifact has no usable file name: {path}")
    return name


def sibling(path, output, label):
    """The manifest records names, and verify() resolves them next to itself."""
    require(path.parent == output.parent,
            f"{label} must be stored next to the manifest: {path.parent}")
    return plain_name(path)


def artifact_path(base, name, label):
    require(isinstance(name, str) and name, f"Missing {label} file name")
    require(Path(name).name == name and name not in (".", ".."),
            f"{label} file name must be a plain name: {name}")
    path = base / name
    # A plain name still lets a symlink point anywhere: file_digest() would then
    # hash a host file the release directory does not actually contain.
    require(not path.is_symlink(), f"{label} must not be a symbolic link: {path}")
    return path


def guard_output(output, artifacts):
    """Refuse an output that would replace one of the hashed artifacts.

    create() digests the boot image, the rootfs image and the desktop profile
    before it writes the manifest, so writing over one of them would destroy the
    artifact and record a digest of content that no longer exists.
    """
    require(output.name and output.name not in (".", ".."),
            f"Manifest output needs a usable file name: {output}")
    for label, path in artifacts:
        require(output != path, f"Manifest output must not be the {label}: {output}")
        if output.exists() and path.exists() and output.samefile(path):
            raise ValueError(f"Manifest output must not be the {label}: {output}")


def write_manifest(output, manifest):
    """Replace the manifest atomically so a failed write keeps the old one."""
    payload = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    handle, temporary = tempfile.mkstemp(
        dir=output.parent, prefix=f".{output.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w") as file:
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, output)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def create(bundle, boot, rootfs, desktop_profile, userspace_commit, userspace_id, output,
           distro=distro_profile.DEFAULT_DISTRO, build_inputs=None):
    # The rootfs is produced by one distribution adapter, so the pair has to
    # record which one: two images with the same kernel bundle are otherwise
    # indistinguishable once they leave this checkout.
    distro_label = distro_profile.manifest_label(distro)
    artifacts = [("boot image", boot), ("rootfs image", rootfs),
                 ("desktop profile", desktop_profile)]
    if build_inputs is not None:
        artifacts.append(("build input record", build_inputs))
    guard_output(output, artifacts)
    require(bundle.is_dir(), f"Missing kernel bundle: {bundle}")
    bundle_id = verify_manifest(bundle)
    require(boot.is_file(), f"Missing boot image: {boot}")
    require(rootfs.is_file(), f"Missing rootfs image: {rootfs}")
    require(desktop_profile.is_file(), f"Missing desktop profile: {desktop_profile}")
    require(userspace_id.strip(), "Userspace source ID must not be empty")
    source_commit = (bundle / "source.commit").read_text().strip()
    release = (bundle / "kernel.release").read_text().strip()
    require(bool(re.fullmatch(r"[0-9a-f]{40}", source_commit)),
            "Kernel source commit must be 40 hexadecimal characters")
    require(release, "Kernel release must not be empty")
    desktop = require_object(load_json(desktop_profile), "Desktop profile")
    desktop_name = desktop.get("desktop")
    require(desktop.get("schema") == SCHEMA and isinstance(desktop_name, str) and desktop_name,
            "Invalid desktop profile")
    distro_profile.validate_desktop(distro, desktop_name)
    require(desktop == desktop_profile_module.manifest(desktop_name, distro_profile.family(distro), distro),
            "Desktop profile does not match the registered profile")
    boot_name = sibling(boot, output, "Boot image")
    rootfs_name = sibling(rootfs, output, "Rootfs image")
    profile_name = sibling(desktop_profile, output, "Desktop profile")
    # The record of what the image was built from travels with the pair: a
    # rolling distribution can never be rebuilt from a package list alone.
    inputs = None
    if build_inputs is not None:
        require(build_inputs.is_file(), f"Missing build input record: {build_inputs}")
        inputs = {"file": sibling(build_inputs, output, "Build input record"),
                  "sha256": file_digest(build_inputs)}
    require(len({boot_name, rootfs_name, profile_name}) == 3,
            "Boot image, rootfs image and desktop profile must have distinct names")
    manifest = {
        "schema": SCHEMA,
        "device": DEVICE,
        "boot_protocol": BOOT_PROTOCOL,
        "kernel": {
            "source_commit": source_commit,
            "bundle_id": bundle_id,
            "release": release,
            "module_abi": release,
            "config_sha256": file_digest(bundle / ".config"),
            "dtb_sha256": file_digest(bundle / DTB),
        },
        "boot": {
            "file": boot_name,
            "sha256": file_digest(boot),
            "initramfs_source_id": source_id(INITRAMFS_SOURCES),
            "packer_source_id": source_id(PACKER_SOURCES),
            "cmdline": canonical_cmdline(),
        },
        "rootfs": {
            "distro": distro_label,
            "file": rootfs_name,
            "desktop": desktop["desktop"],
            "userspace_commit": commit_format(userspace_commit.strip() or None),
            "userspace_source_id": userspace_id.strip(),
            "image_sha256": file_digest(rootfs),
            "module_abi": release,
            "desktop_profile_sha256": file_digest(desktop_profile),
            "desktop_profile_file": profile_name,
        },
    }
    if inputs is not None:
        manifest["rootfs"]["build_inputs"] = inputs
    write_manifest(output, manifest)
    return manifest


def verify(manifest_path, bundle=None):
    manifest = require_object(load_json(manifest_path), "Compatibility manifest")
    base = manifest_path.parent
    require(manifest.get("schema") == SCHEMA, "Unsupported compatibility manifest schema")
    require(manifest.get("device") == DEVICE, "Device mismatch")
    require(manifest.get("boot_protocol") == BOOT_PROTOCOL, "Boot protocol mismatch")
    kernel = require_object(manifest.get("kernel"), "Kernel section")
    boot = require_object(manifest.get("boot"), "Boot section")
    rootfs = require_object(manifest.get("rootfs"), "Rootfs section")
    release = kernel["release"]
    require(kernel["module_abi"] == release == rootfs["module_abi"], "Module ABI mismatch")
    require(rootfs["distro"] in distro_profile.manifest_labels(),
            f"Unknown distribution in the manifest: {rootfs['distro']!r}")
    distro_name = distro_profile.distro_for_manifest_label(rootfs["distro"])
    desktop_name = rootfs.get("desktop")
    require(isinstance(desktop_name, str) and desktop_name,
            "Missing desktop profile name in rootfs section")
    distro_profile.validate_desktop(distro_name, desktop_name)
    require(rootfs["userspace_source_id"], "Missing userspace source ID")
    commit_format(rootfs["userspace_commit"])
    require(boot["cmdline"] == canonical_cmdline(), "Boot cmdline differs from the canonical file")

    boot_path = artifact_path(base, boot["file"], "Boot image")
    rootfs_path = artifact_path(base, rootfs["file"], "Rootfs image")
    profile_path = artifact_path(base, rootfs["desktop_profile_file"], "Desktop profile")
    require(len({boot_path.name, rootfs_path.name, profile_path.name}) == 3,
            "Boot image, rootfs image and desktop profile must have distinct names")
    require(file_digest(boot_path) == boot["sha256"], "Boot image hash mismatch")
    require(file_digest(rootfs_path) == rootfs["image_sha256"], "Rootfs image hash mismatch")
    require(file_digest(profile_path) == rootfs["desktop_profile_sha256"],
            "Desktop profile hash mismatch")
    # Manifests written before the record existed are still valid; one that
    # names a record must contain that exact record.
    inputs = rootfs.get("build_inputs")
    if inputs is not None:
        inputs = require_object(inputs, "Build input record")
        inputs_path = artifact_path(base, inputs["file"], "Build input record")
        require(file_digest(inputs_path) == inputs["sha256"],
                "Build input record hash mismatch")
    profile = require_object(load_json(profile_path), "Desktop profile")
    require(profile.get("desktop") == rootfs["desktop"], "Desktop profile name mismatch")
    require(profile == desktop_profile_module.manifest(desktop_name, distro_profile.family(distro_name), distro_name),
            "Desktop profile does not match the registered profile")
    require(boot["initramfs_source_id"] == source_id(INITRAMFS_SOURCES),
            "Initramfs source ID mismatch")
    require(boot["packer_source_id"] == source_id(PACKER_SOURCES), "Boot packer source ID mismatch")

    if bundle is not None:
        require(bundle.is_dir(), f"Missing kernel bundle: {bundle}")
        bundle_id = verify_manifest(bundle)
        require((bundle / "source.commit").read_text().strip() == kernel["source_commit"],
                "Kernel source commit mismatch")
        require(bundle_id == kernel["bundle_id"], "Kernel bundle ID mismatch")
        require((bundle / "kernel.release").read_text().strip() == release, "Kernel release mismatch")
        require(file_digest(bundle / ".config") == kernel["config_sha256"], "Kernel config hash mismatch")
        require(file_digest(bundle / DTB) == kernel["dtb_sha256"], "Kernel DTB hash mismatch")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create")
    create_parser.add_argument("--bundle", type=Path, required=True)
    create_parser.add_argument("--boot", type=Path, required=True)
    create_parser.add_argument("--rootfs", type=Path, required=True)
    create_parser.add_argument("--desktop-profile", type=Path, required=True)
    create_parser.add_argument("--userspace-commit", default="")
    create_parser.add_argument("--userspace-source-id", required=True)
    create_parser.add_argument("--distro", default=distro_profile.DEFAULT_DISTRO,
                               choices=tuple(distro_profile.DISTROS))
    create_parser.add_argument("--build-inputs", type=Path,
                               help="record of the offline inputs the rootfs used")
    create_parser.add_argument("--output", type=Path, required=True)

    verify_parser = subparsers.add_parser("verify")
    verify_parser.add_argument("manifest", type=Path)
    verify_parser.add_argument("--bundle", type=Path)

    args = parser.parse_args()
    try:
        if args.command == "create":
            create(args.bundle.resolve(), args.boot.resolve(), args.rootfs.resolve(),
                   args.desktop_profile.resolve(), args.userspace_commit,
                   args.userspace_source_id, args.output.resolve(), args.distro,
                   args.build_inputs.resolve() if args.build_inputs else None)
            print(args.output.resolve())
        else:
            manifest = verify(args.manifest.resolve(),
                              args.bundle.resolve() if args.bundle else None)
            print(f"[PASS] Compatibility manifest: {manifest['rootfs']['distro']} "
                  f"{manifest['rootfs']['desktop']} {manifest['kernel']['release']}")
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"[FAIL] {error}\n")


if __name__ == "__main__":
    main()
