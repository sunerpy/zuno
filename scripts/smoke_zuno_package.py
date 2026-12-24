#!/usr/bin/env python3
"""Smoke a built Zuno package archive without relying on an installed Zuno."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile


# Machine identity of each target's executables, checked from the file headers
# so a cross-built archive is proven to hold binaries for the target it claims
# even when this host cannot execute them.
PE_MACHINES = {"x86_64": 0x8664, "aarch64": 0xAA64}
MACHO_CPUTYPES = {"x86_64": 0x01000007, "aarch64": 0x0100000C}
ELF_MACHINES = {"x86_64": 0x3E, "aarch64": 0xB7}

# ELF constants read by has_packed_relative_relocations.
PT_DYNAMIC = 2
DT_NULL = 0
DT_RELR = 36


def binary_machine(path: Path) -> str:
    """Return ``<format>:<machine>`` for a PE, Mach-O or ELF executable."""
    with path.open("rb") as stream:
        header = stream.read(64)
        if header[:2] == b"MZ":
            offset = int.from_bytes(header[0x3C:0x40], "little")
            stream.seek(offset)
            signature = stream.read(4)
            if signature != b"PE\0\0":
                raise RuntimeError(f"{path.name}: missing PE signature")
            machine = int.from_bytes(stream.read(2), "little")
            return f"pe:{machine:#06x}"
        if header[:4] == b"\x7fELF":
            little = header[5] == 1
            machine = int.from_bytes(header[18:20], "little" if little else "big")
            return f"elf:{machine:#04x}"
        magic = header[:4]
        if magic in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):
            cputype = int.from_bytes(header[4:8], "little")
            return f"macho:{cputype:#010x}"
        if magic in (b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce"):
            cputype = int.from_bytes(header[4:8], "big")
            return f"macho:{cputype:#010x}"
        if magic in (b"\xca\xfe\xba\xbe",):
            return "macho:universal"
    raise RuntimeError(f"{path.name}: not a PE, ELF or Mach-O executable")


def has_packed_relative_relocations(path: Path) -> bool:
    """Whether an ELF64 executable's dynamic segment carries DT_RELR.

    Linking with ``-z pack-relative-relocs`` moves the relative relocations
    into ``.relr.dyn`` and records it as DT_RELR. A linker that does not support
    the option only warns, so the packaged bytes are the evidence.
    """
    with path.open("rb") as stream:
        header = stream.read(64)
        if header[:4] != b"\x7fELF":
            raise RuntimeError(f"{path.name}: not an ELF executable")
        if header[4] != 2:
            raise RuntimeError(f"{path.name}: only ELF64 executables are supported")
        order = "little" if header[5] == 1 else "big"
        phoff = int.from_bytes(header[32:40], order)
        phentsize = int.from_bytes(header[54:56], order)
        phnum = int.from_bytes(header[56:58], order)
        for index in range(phnum):
            stream.seek(phoff + index * phentsize)
            program_header = stream.read(phentsize)
            if int.from_bytes(program_header[0:4], order) != PT_DYNAMIC:
                continue
            stream.seek(int.from_bytes(program_header[8:16], order))
            dynamic = stream.read(int.from_bytes(program_header[32:40], order))
            for start in range(0, len(dynamic) - 15, 16):
                tag = int.from_bytes(dynamic[start : start + 8], order, signed=True)
                if tag == DT_NULL:
                    break
                if tag == DT_RELR:
                    return True
            return False
    return False


def expected_machine(target: str) -> str:
    arch = target.split("-", 1)[0]
    if "windows" in target:
        return f"pe:{PE_MACHINES[arch]:#06x}"
    if "apple" in target:
        return f"macho:{MACHO_CPUTYPES[arch]:#010x}"
    return f"elf:{ELF_MACHINES[arch]:#04x}"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument(
        "--exec-timeout",
        type=float,
        default=30.0,
        help=(
            "seconds allowed for each execution of the packaged binaries (default 30); "
            "raise it when the target runs under Rosetta 2, whose first launch translates "
            "the whole binary"
        ),
    )
    parser.add_argument(
        "--execution-note",
        default=None,
        help="recorded in the report as executionNote, e.g. how a cross-built target was executed",
    )
    parser.add_argument(
        "--layout-only",
        action="store_true",
        help=(
            "verify the archive layout and the machine type of every executable "
            "without running anything; for a target this host cannot execute "
            "(the report says so instead of claiming a native smoke)"
        ),
    )
    parser.add_argument(
        "--require-relr",
        action="store_true",
        help=(
            "fail unless every executable this build links for a Linux package (zuno, "
            "codex-code-mode-host, codex-exec-server, bwrap) carries DT_RELR; the bundled "
            "ripgrep is a prebuilt download and is not checked"
        ),
    )
    args = parser.parse_args()

    is_windows = "windows" in args.target
    is_linux = "linux" in args.target
    suffix = ".exe" if is_windows else ""
    with tempfile.TemporaryDirectory(prefix="zuno-package-smoke-") as directory:
        root = Path(directory)
        isolated_home = root / "home"
        zuno_home = root / "zuno-home"
        isolated_home.mkdir()
        zuno_home.mkdir()
        runtime_env = os.environ.copy()
        runtime_env.pop("CODEX_HOME", None)
        runtime_env["HOME"] = str(isolated_home)
        runtime_env["ZUNO_HOME"] = str(zuno_home)
        with tarfile.open(args.archive, "r:gz") as archive:
            archive.extractall(root, filter="data")

        metadata = json.loads((root / "codex-package.json").read_text())
        expected = {
            "target": args.target,
            "variant": "zuno",
            "entrypoint": f"bin/zuno{suffix}",
        }
        for field, value in expected.items():
            if metadata.get(field) != value:
                raise RuntimeError(
                    f"invalid package metadata {field}: {metadata.get(field)!r} != {value!r}"
                )

        binary = root / f"bin/zuno{suffix}"
        host = root / f"bin/codex-code-mode-host{suffix}"
        exec_server = root / f"bin/codex-exec-server{suffix}"
        ripgrep = root / f"codex-path/rg{suffix}"
        required = [binary, host, exec_server, ripgrep]
        if is_linux:
            required.append(root / "codex-resources/bwrap")
        if is_windows:
            required.extend(
                [
                    root / "codex-resources/codex-command-runner.exe",
                    root / "codex-resources/codex-windows-sandbox-setup.exe",
                ]
            )
        missing = [str(path.relative_to(root)) for path in required if not path.is_file()]
        if missing:
            raise RuntimeError(f"package is missing required files: {missing}")

        # Every shipped executable must be built for the target the archive names.
        wanted = expected_machine(args.target)
        machines = {}
        for path in required:
            machine = binary_machine(path)
            machines[str(path.relative_to(root))] = machine
            if machine != wanted and machine != "macho:universal":
                raise RuntimeError(
                    f"{path.relative_to(root)} is built for {machine}, expected {wanted} for {args.target}"
                )

        relr_verified = []
        if args.require_relr:
            if not is_linux:
                raise RuntimeError("--require-relr applies to Linux packages only")
            for path in (binary, host, exec_server, root / "codex-resources/bwrap"):
                name = str(path.relative_to(root))
                if not has_packed_relative_relocations(path):
                    raise RuntimeError(
                        f"{name} has no DT_RELR: it was not linked with -z pack-relative-relocs"
                    )
                relr_verified.append(name)

        if args.layout_only:
            report = {
                "archive": str(args.archive),
                "archiveSha256": sha256(args.archive),
                "target": args.target,
                "executed": False,
                "executionSkipped": (
                    "cross-built for an architecture the packaging runner cannot execute; "
                    "layout and machine types verified, no binary was run"
                ),
                "nativeAcp": False,
                "automaticUpdateBlocked": None,
                "managedDaemonBlocked": None,
                "companionExecutableChecks": [],
                "binaryMachines": machines,
                "relrVerified": relr_verified,
                "requiredFiles": [str(path.relative_to(root)) for path in required],
            }
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0

        companion_checks = []
        for name, command in (
            ("codeModeHost", [str(host), "--help"]),
            ("execServer", [str(exec_server), "--version"]),
            ("ripgrep", [str(ripgrep), "--version"]),
        ):
            result = subprocess.run(
                command,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=args.exec_timeout,
                env=runtime_env,
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"packaged {name} executable smoke failed: "
                    f"{result.stdout}{result.stderr}"
                )
            companion_checks.append(name)
        if is_linux:
            bwrap = root / "codex-resources/bwrap"
            result = subprocess.run(
                [str(bwrap), "--version"],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=args.exec_timeout,
                env=runtime_env,
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"packaged bwrap executable smoke failed: {result.stdout}{result.stderr}"
                )
            companion_checks.append("bwrap")

        version = subprocess.run(
            [str(binary), "--version"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=args.exec_timeout,
            env=runtime_env,
            check=True,
        ).stdout.strip()
        if not version.startswith("zuno "):
            raise RuntimeError(f"unexpected product version output: {version!r}")

        initialize = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "zuno-package-smoke", "version": "1"},
                },
            },
            separators=(",", ":"),
        )
        acp = subprocess.run(
            [str(binary), "acp"],
            input=initialize + "\n",
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=args.exec_timeout,
            env=runtime_env,
            check=True,
        )
        frames = [json.loads(line) for line in acp.stdout.splitlines() if line.strip()]
        response = next(frame for frame in frames if frame.get("id") == 1)
        if response.get("result", {}).get("agentInfo", {}).get("name") != "Zuno":
            raise RuntimeError(f"native ACP identity mismatch: {response}")

        if is_windows:
            for name, helper in (
                ("commandRunner", root / "codex-resources/codex-command-runner.exe"),
                (
                    "sandboxSetup",
                    root / "codex-resources/codex-windows-sandbox-setup.exe",
                ),
            ):
                result = subprocess.run(
                    [str(helper)],
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=args.exec_timeout,
                    env=runtime_env,
                    check=False,
                )
                if result.returncode == 0:
                    raise RuntimeError(
                        f"packaged {name} unexpectedly accepted a missing protocol payload"
                    )
                companion_checks.append(name)
        update = subprocess.run(
            [str(binary), "update"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=args.exec_timeout,
            env=runtime_env,
            check=False,
        )
        update_output = update.stdout + update.stderr
        if update.returncode == 0 or "github.com/sunerpy/zuno/releases" not in update_output:
            raise RuntimeError(f"Zuno update did not fail closed: {update_output}")
        if "@openai/codex" in update_output or "chatgpt.com/codex" in update_output:
            raise RuntimeError(f"Zuno update exposed a Codex installer: {update_output}")

        daemon = subprocess.run(
            [str(binary), "remote-control", "start"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=args.exec_timeout,
            env=runtime_env,
            check=False,
        )
        daemon_output = daemon.stdout + daemon.stderr
        if daemon.returncode == 0 or "managed app-server daemon mutation is disabled" not in daemon_output:
            raise RuntimeError(f"managed daemon did not fail closed: {daemon_output}")

        report = {
            "archive": str(args.archive),
            "archiveSha256": sha256(args.archive),
            "target": args.target,
            "version": version,
            "executed": True,
            "executionNote": args.execution_note,
            "binaryMachines": machines,
            "relrVerified": relr_verified,
            "nativeAcp": True,
            "automaticUpdateBlocked": True,
            "companionExecutableChecks": companion_checks,
            "managedDaemonBlocked": True,
            "requiredFiles": [str(path.relative_to(root)) for path in required],
        }
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
