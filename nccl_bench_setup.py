#!/usr/bin/env python3
"""Set up and run NCCL benchmarks (nvidia/nccl-tests) for multi-node GPU clusters on Ubuntu.

Subcommands:
  driver   Install the NVIDIA driver and GPU daemons (persistenced, fabric manager, DCGM,
           nvidia_peermem, RDMA userspace) locally and on all hosts
  check    Preflight: driver, daemons, GPUs, CUDA, NCCL, MPI, SSH reachability of all hosts
  install  apt-install build deps, OpenMPI and NCCL (locally and optionally on all hosts)
  build    Clone and build nccl-tests with MPI support (optionally sync to all hosts)
  run      Launch a benchmark across the cluster with mpirun and summarise results
  all      driver + install + build + check + run

Examples:
  ./nccl_bench_setup.py driver --hosts node1,node2 --driver-version 550 --install-dcgm
  ./nccl_bench_setup.py all --hosts node1,node2 --gpus-per-node 8
  ./nccl_bench_setup.py run --hostfile hosts.txt --test all_reduce_perf -b 8 -e 8G -f 2
  ./nccl_bench_setup.py run --hosts node1,node2 --gpus-per-node 8 --ib-hca mlx5 --socket-ifname eth0

Requirements: Ubuntu 20.04+, passwordless SSH between nodes, sudo on every node
(for `driver` and `install`), and the same install path on every node (or a shared
filesystem). A freshly installed driver needs a reboot before it loads: `driver`
(and `all`) exit with code 3 and list the hosts to reboot; reboot them and re-run.
MLNX_OFED / DOCA-OFED and Blackwell NVLink5 (nvlsm) are not handled by this script.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

NCCL_TESTS_REPO = "https://github.com/NVIDIA/nccl-tests.git"
DEFAULT_PREFIX = Path.home() / "nccl-bench"
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=10"]

BUILD_PACKAGES = [
    "build-essential",
    "git",
    "wget",
    "ca-certificates",
    "openssh-client",
    "openssh-server",
    "rsync",
    "pciutils",
    "numactl",
    "openmpi-bin",
    "libopenmpi-dev",
]

RDMA_PACKAGES = ["rdma-core", "ibverbs-utils", "infiniband-diags", "perftest"]
REBOOT_EXIT_CODE = 3


class RebootRequired(Exception):
    def __init__(self, hosts: list[str]):
        super().__init__(", ".join(hosts))
        self.hosts = hosts


@dataclass(frozen=True)
class Host:
    name: str
    slots: int


def log(msg: str) -> None:
    print(f"[nccl-bench] {msg}", flush=True)


def run(cmd: Sequence[str] | str, *, check: bool = True, capture: bool = False,
        cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    shell = isinstance(cmd, str)
    printable = cmd if shell else shlex.join(cmd)
    log(f"$ {printable}")
    return subprocess.run(
        cmd, shell=shell, check=check, cwd=cwd, env=env, text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
    )


def ssh(host: str, remote_cmd: str, *, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    return run(["ssh", *SSH_OPTS, host, remote_cmd], check=check, capture=capture)


def is_local(host: str) -> bool:
    import socket
    return host in {"localhost", "127.0.0.1", socket.gethostname(), socket.getfqdn()}


def sudo_prefix() -> list[str]:
    return [] if os.geteuid() == 0 else ["sudo"]


def ubuntu_info() -> tuple[str, str]:
    info: dict[str, str] = {}
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                info[k] = v.strip('"')
    except OSError:
        pass
    return info.get("ID", ""), info.get("VERSION_ID", "")


def parse_hosts(args: argparse.Namespace) -> list[Host]:
    hosts: list[Host] = []
    if args.hostfile:
        for raw in Path(args.hostfile).read_text().splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split()
            slots = args.gpus_per_node
            for p in parts[1:]:
                if p.startswith("slots="):
                    slots = int(p.split("=", 1)[1])
            hosts.append(Host(parts[0], slots))
    elif args.hosts:
        hosts = [Host(h.strip(), args.gpus_per_node) for h in args.hosts.split(",") if h.strip()]
    else:
        hosts = [Host("localhost", args.gpus_per_node)]
    return hosts


def detect_gpu_count() -> int:
    if not shutil.which("nvidia-smi"):
        return 0
    out = run(["nvidia-smi", "-L"], check=False, capture=True)
    return sum(1 for line in (out.stdout or "").splitlines() if line.startswith("GPU "))


def find_cuda_home() -> Path | None:
    env = os.environ.get("CUDA_HOME")
    if env and Path(env, "bin/nvcc").exists():
        return Path(env)
    nvcc = shutil.which("nvcc")
    if nvcc:
        return Path(nvcc).resolve().parent.parent
    for cand in sorted(Path("/usr/local").glob("cuda*"), reverse=True):
        if (cand / "bin/nvcc").exists():
            return cand
    return None


def find_nccl_home() -> Path | None:
    """Return a prefix containing include/nccl.h, or None if only on default system paths."""
    env = os.environ.get("NCCL_HOME")
    if env and Path(env, "include/nccl.h").exists():
        return Path(env)
    for cand in (Path("/usr"), Path("/usr/local"), Path("/usr/local/nccl")):
        if (cand / "include/nccl.h").exists():
            return cand
    for inc in Path("/usr/include").glob("*/nccl.h"):
        return inc.parent.parent
    return None


def find_mpi_home() -> Path | None:
    env = os.environ.get("MPI_HOME")
    if env and Path(env).exists():
        return Path(env)
    mpicc = shutil.which("mpicc")
    if not mpicc:
        return None
    res = run([mpicc, "--showme:incdirs"], check=False, capture=True)
    if res.returncode == 0 and res.stdout.strip():
        inc = Path(res.stdout.split()[0])
        return inc.parent if inc.name == "include" else inc.parent.parent
    return Path("/usr/lib/x86_64-linux-gnu/openmpi")


def cuda_repo_available() -> bool:
    res = run("apt-cache policy libnccl2 | grep -q Candidate", check=False, capture=True)
    return res.returncode == 0


def add_cuda_repo() -> None:
    distro, version = ubuntu_info()
    if distro != "ubuntu":
        raise SystemExit("This script targets Ubuntu only.")
    arch = "arm64" if os.uname().machine in {"aarch64", "arm64"} else "x86_64"
    repo = f"ubuntu{version.replace('.', '')}/{arch}"
    deb = "cuda-keyring_1.1-1_all.deb"
    url = f"https://developer.download.nvidia.com/compute/cuda/repos/{repo}/{deb}"
    run(["wget", "-q", "-O", f"/tmp/{deb}", url])
    run([*sudo_prefix(), "dpkg", "-i", f"/tmp/{deb}"])


def write_root_file(path: str, content: str) -> None:
    log(f"writing {path}")
    subprocess.run([*sudo_prefix(), "tee", path], input=content, text=True, check=True,
                   stdout=subprocess.DEVNULL)


def apt_install(packages: Sequence[str]) -> None:
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    run([*sudo_prefix(), "apt-get", "install", "-y", *packages], env=env)


def systemd_enable(unit: str) -> bool:
    res = run([*sudo_prefix(), "systemctl", "enable", "--now", unit], check=False)
    return res.returncode == 0


def systemd_active(unit: str) -> bool:
    return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0


def systemd_unit_exists(unit: str) -> bool:
    res = subprocess.run(["systemctl", "list-unit-files", f"{unit}.service"],
                         capture_output=True, text=True)
    return unit in res.stdout


def driver_loaded() -> bool:
    return shutil.which("nvidia-smi") is not None and \
        subprocess.run(["nvidia-smi", "-L"], capture_output=True).returncode == 0


def installed_driver_major() -> str | None:
    if shutil.which("nvidia-smi"):
        res = subprocess.run(["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
                             capture_output=True, text=True)
        first = res.stdout.strip().splitlines()[:1]
        if res.returncode == 0 and first:
            return first[0].split(".")[0]
    try:
        m = re.search(r"Kernel Module\s+(\d+)", Path("/proc/driver/nvidia/version").read_text())
        if m:
            return m.group(1)
    except OSError:
        pass
    res = subprocess.run(["dpkg-query", "-W", "-f=${Package}\\n", "nvidia-driver-*", "nvidia-open-*"],
                         capture_output=True, text=True)
    for pkg in res.stdout.split():
        m = re.search(r"(?:nvidia-driver|nvidia-open)-(\d+)", pkg)
        if m:
            return m.group(1)
    return None


def has_nvswitch() -> bool:
    if Path("/proc/driver/nvidia-nvswitch").exists():
        return True
    if not shutil.which("lspci"):
        return False
    res = subprocess.run(["lspci", "-d", "10de:"], capture_output=True, text=True)
    return bool(re.search(r"NVSwitch|Bridge: NVIDIA", res.stdout))


def has_infiniband() -> bool:
    ib = Path("/sys/class/infiniband")
    return ib.exists() and any(ib.iterdir())


def blacklist_nouveau() -> None:
    write_root_file("/etc/modprobe.d/blacklist-nouveau.conf",
                    "blacklist nouveau\noptions nouveau modeset=0\n")
    if subprocess.run("lsmod | grep -qw nouveau", shell=True).returncode == 0:
        log("nouveau is loaded; a reboot is required before the NVIDIA driver can bind")
        run([*sudo_prefix(), "update-initramfs", "-u"], check=False)


def driver_packages(args: argparse.Namespace) -> list[str]:
    ver = args.driver_version
    if args.driver_source == "cuda":
        if args.open_kernel:
            return [f"nvidia-open-{ver}" if ver else "nvidia-open"]
        return [f"cuda-drivers-{ver}" if ver else "cuda-drivers"]
    if not ver:
        return []
    suffix = "-server-open" if args.open_kernel else "-server"
    return [f"nvidia-driver-{ver}{suffix}", f"nvidia-utils-{ver}{suffix}"]


def driver_local(args: argparse.Namespace) -> bool:
    """Install driver + daemons on this host. Returns True if a reboot is needed."""
    sp = sudo_prefix()
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    reboot_needed = False

    run([*sp, "apt-get", "update", "-y"], env=env)
    apt_install(["build-essential", "dkms", "pciutils", "ubuntu-drivers-common",
                 f"linux-headers-{os.uname().release}"])
    blacklist_nouveau()

    if args.driver_source == "cuda" and not cuda_repo_available():
        log("Adding NVIDIA CUDA apt repository")
        add_cuda_repo()
        run([*sp, "apt-get", "update", "-y"], env=env)

    if driver_loaded() and not args.force_driver:
        log(f"NVIDIA driver already active (major {installed_driver_major()}); skipping driver install")
    else:
        pkgs = driver_packages(args)
        if pkgs:
            apt_install(pkgs)
        else:
            run([*sp, "ubuntu-drivers", "install", "--gpgpu"], env=env)
        run([*sp, "modprobe", "nvidia"], check=False)
        if not driver_loaded():
            reboot_needed = True

    major = args.driver_version or installed_driver_major()
    if not major:
        raise SystemExit("Could not determine installed NVIDIA driver version; pass --driver-version.")
    log(f"NVIDIA driver branch: {major}")

    if args.fabric_manager == "yes" or (args.fabric_manager == "auto" and has_nvswitch()):
        apt_install([f"nvidia-fabricmanager-{major}"])
        systemd_enable("nvidia-fabricmanager")
    else:
        log("Skipping NVIDIA Fabric Manager (no NVSwitch detected or disabled)")

    if systemd_unit_exists("nvidia-persistenced"):
        systemd_enable("nvidia-persistenced")
    elif driver_loaded():
        run([*sp, "nvidia-smi", "-pm", "1"], check=False)

    if args.install_dcgm:
        if not cuda_repo_available():
            add_cuda_repo()
            run([*sp, "apt-get", "update", "-y"], env=env)
        apt_install(["datacenter-gpu-manager"])
        systemd_enable("nvidia-dcgm")

    if has_infiniband() or args.rdma_userspace:
        apt_install(RDMA_PACKAGES)
        if args.peermem != "no":
            run([*sp, "modprobe", "nvidia_peermem"], check=False)
            write_root_file("/etc/modules-load.d/nvidia-peermem.conf", "nvidia_peermem\n")
    else:
        log("No InfiniBand/RoCE devices found; skipping RDMA userspace and nvidia_peermem")

    if driver_loaded():
        run(["nvidia-smi"], check=False)
    return reboot_needed


def driver_flags(args: argparse.Namespace) -> list[str]:
    flags = ["--driver-source", args.driver_source, "--fabric-manager", args.fabric_manager,
             "--peermem", args.peermem]
    if args.driver_version:
        flags += ["--driver-version", args.driver_version]
    for attr, flag in (("open_kernel", "--open-kernel"), ("force_driver", "--force-driver"),
                       ("install_dcgm", "--install-dcgm"), ("rdma_userspace", "--rdma-userspace")):
        if getattr(args, attr):
            flags.append(flag)
    return flags


def cmd_driver(args: argparse.Namespace) -> None:
    need_reboot: list[str] = []
    if driver_local(args):
        need_reboot.append("localhost")
    need_reboot += run_on_remote_hosts(args, "driver-local", driver_flags(args))
    if need_reboot:
        raise RebootRequired(need_reboot)


def cmd_driver_local(args: argparse.Namespace) -> None:
    if driver_local(args):
        sys.exit(REBOOT_EXIT_CODE)


def local_install(skip_nccl: bool, install_cuda_toolkit: bool) -> None:
    sp = sudo_prefix()
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    run([*sp, "apt-get", "update", "-y"], env=env)
    run([*sp, "apt-get", "install", "-y", *BUILD_PACKAGES], env=env)

    if not skip_nccl or install_cuda_toolkit:
        if not shutil.which("nvidia-smi"):
            log("WARNING: nvidia-smi not found; install the NVIDIA driver first.")
        if not cuda_repo_available():
            log("Adding NVIDIA CUDA apt repository")
            add_cuda_repo()
            run([*sp, "apt-get", "update", "-y"], env=env)

    if install_cuda_toolkit and find_cuda_home() is None:
        run([*sp, "apt-get", "install", "-y", "cuda-toolkit"], env=env)
    if not skip_nccl:
        run([*sp, "apt-get", "install", "-y", "libnccl2", "libnccl-dev"], env=env)


def run_on_remote_hosts(args: argparse.Namespace, subcommand: str, flags: Sequence[str]) -> list[str]:
    """Copy this script to each remote host and run a subcommand there.

    Returns hosts that exited with REBOOT_EXIT_CODE.
    """
    reboot_hosts: list[str] = []
    script = Path(__file__).resolve()
    remote_script = "/tmp/nccl_bench_setup.py"
    for host in parse_hosts(args):
        if is_local(host.name):
            continue
        log(f"Running `{subcommand}` on {host.name}")
        run(["scp", *SSH_OPTS, str(script), f"{host.name}:{remote_script}"])
        res = ssh(host.name, f"python3 {remote_script} {subcommand} {shlex.join(flags)}", check=False)
        if res.returncode == REBOOT_EXIT_CODE:
            reboot_hosts.append(host.name)
        elif res.returncode != 0:
            raise SystemExit(f"`{subcommand}` failed on {host.name} (exit {res.returncode})")
    return reboot_hosts


def install_flags(args: argparse.Namespace) -> list[str]:
    flags: list[str] = []
    if args.skip_nccl:
        flags.append("--skip-nccl")
    if args.install_cuda_toolkit:
        flags.append("--install-cuda-toolkit")
    return flags


def cmd_install(args: argparse.Namespace) -> None:
    local_install(args.skip_nccl, args.install_cuda_toolkit)
    run_on_remote_hosts(args, "install-local", install_flags(args))


def cmd_install_local(args: argparse.Namespace) -> None:
    local_install(args.skip_nccl, args.install_cuda_toolkit)


def cmd_build(args: argparse.Namespace) -> None:
    prefix = Path(args.prefix).expanduser().resolve()
    prefix.mkdir(parents=True, exist_ok=True)
    src = prefix / "nccl-tests"

    cuda_home = Path(args.cuda_home) if args.cuda_home else find_cuda_home()
    if cuda_home is None:
        raise SystemExit("CUDA toolkit (nvcc) not found. Use `install --install-cuda-toolkit` or set --cuda-home.")
    nccl_home = Path(args.nccl_home) if args.nccl_home else find_nccl_home()
    mpi_home = Path(args.mpi_home) if args.mpi_home else find_mpi_home()
    if mpi_home is None:
        raise SystemExit("MPI not found. Run `install` first or set --mpi-home.")

    if src.exists():
        run(["git", "fetch", "--tags", "origin"], cwd=src)
    else:
        run(["git", "clone", NCCL_TESTS_REPO, str(src)])
    run(["git", "checkout", args.ref], cwd=src)
    if args.ref in {"master", "main"}:
        run(["git", "pull", "--ff-only"], cwd=src, check=False)

    make_cmd = ["make", f"-j{args.jobs}", "MPI=1", f"MPI_HOME={mpi_home}", f"CUDA_HOME={cuda_home}"]
    if nccl_home:
        make_cmd.append(f"NCCL_HOME={nccl_home}")
    if args.gencode:
        make_cmd.append(f"NVCC_GENCODE={args.gencode}")
    run(["make", "clean"], cwd=src, check=False)
    run(make_cmd, cwd=src)

    binary = src / "build" / "all_reduce_perf"
    if not binary.exists():
        raise SystemExit(f"Build finished but {binary} is missing.")
    log(f"Built nccl-tests at {src / 'build'}")

    if args.sync:
        for host in parse_hosts(args):
            if is_local(host.name):
                continue
            log(f"Syncing build to {host.name}")
            ssh(host.name, f"mkdir -p {shlex.quote(str(prefix))}")
            run(["rsync", "-az", "--delete", "-e", "ssh " + " ".join(SSH_OPTS),
                 f"{src}/", f"{host.name}:{src}/"])


def cmd_check(args: argparse.Namespace) -> bool:
    ok = True

    def report(name: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= good
        log(f"{'OK  ' if good else 'FAIL'} {name} {detail}")

    gpus = detect_gpu_count()
    report("NVIDIA driver", driver_loaded(), f"(major {installed_driver_major()})")
    report("GPUs detected", gpus > 0, f"({gpus})")
    if systemd_unit_exists("nvidia-persistenced"):
        report("nvidia-persistenced", systemd_active("nvidia-persistenced"))
    if has_nvswitch():
        report("nvidia-fabricmanager", systemd_active("nvidia-fabricmanager"))
    if has_infiniband():
        peermem = subprocess.run("lsmod | grep -qw nvidia_peermem", shell=True).returncode == 0
        report("nvidia_peermem (GPUDirect RDMA)", peermem)
    cuda = find_cuda_home()
    report("CUDA toolkit", cuda is not None, str(cuda or ""))
    nccl = find_nccl_home()
    report("NCCL headers", nccl is not None, str(nccl or ""))
    report("mpirun", shutil.which("mpirun") is not None)
    binary = Path(args.prefix).expanduser() / "nccl-tests" / "build" / args.test
    report(f"{args.test} built", binary.exists(), str(binary))

    for host in parse_hosts(args):
        if is_local(host.name):
            continue
        res = ssh(host.name, f"test -x {shlex.quote(str(binary))} && nvidia-smi -L | wc -l && which mpirun",
                  check=False, capture=True)
        lines = (res.stdout or "").strip().splitlines()
        good = res.returncode == 0
        report(f"remote {host.name}", good, f"GPUs={lines[0]}" if good and lines else (res.stdout or "").strip()[-200:])
    return ok


def write_hostfile(hosts: list[Host], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{h.name} slots={h.slots}\n" for h in hosts))
    return path


def build_mpirun_cmd(args: argparse.Namespace, hosts: list[Host], hostfile: Path, binary: Path) -> list[str]:
    total = sum(h.slots for h in hosts)
    env_vars: dict[str, str] = {
        "NCCL_DEBUG": args.nccl_debug,
        "LD_LIBRARY_PATH": os.environ.get("LD_LIBRARY_PATH", ""),
    }
    if args.socket_ifname:
        env_vars["NCCL_SOCKET_IFNAME"] = args.socket_ifname
    if args.ib_hca:
        env_vars["NCCL_IB_HCA"] = args.ib_hca
    if args.disable_ib:
        env_vars["NCCL_IB_DISABLE"] = "1"
    if args.gdr_level:
        env_vars["NCCL_NET_GDR_LEVEL"] = args.gdr_level
    for kv in args.env or []:
        k, _, v = kv.partition("=")
        env_vars[k] = v

    cmd = ["mpirun", "--allow-run-as-root", "-np", str(total), "--hostfile", str(hostfile),
           "--bind-to", "none", "--map-by", f"ppr:{hosts[0].slots}:node",
           "--mca", "btl_tcp_if_exclude", "lo,docker0"]
    if args.mpi_ifname:
        cmd += ["--mca", "btl_tcp_if_include", args.mpi_ifname, "--mca", "oob_tcp_if_include", args.mpi_ifname]
    for k, v in env_vars.items():
        if v != "":
            cmd += ["-x", f"{k}={v}"]

    cmd += [str(binary), "-b", args.begin, "-e", args.end, "-f", str(args.factor),
            "-g", "1", "-n", str(args.iters), "-w", str(args.warmup), "-c", str(args.check_data)]
    if args.extra:
        cmd += shlex.split(args.extra)
    return cmd


def parse_results(output: str) -> tuple[list[dict[str, float | int | str]], float | None]:
    rows: list[dict[str, float | int | str]] = []
    avg_bus: float | None = None
    for line in output.splitlines():
        m = re.search(r"Avg bus bandwidth\s*:\s*([\d.]+)", line)
        if m:
            avg_bus = float(m.group(1))
            continue
        if line.lstrip().startswith("#"):
            continue
        tokens = line.split()
        if len(tokens) >= 12 and tokens[0].isdigit() and tokens[1].isdigit():
            try:
                rows.append({
                    "size_bytes": int(tokens[0]),
                    "count": int(tokens[1]),
                    "type": tokens[2],
                    "oop_time_us": float(tokens[-8]),
                    "oop_algbw_gbs": float(tokens[-7]),
                    "oop_busbw_gbs": float(tokens[-6]),
                    "oop_wrong": tokens[-5],
                    "ip_time_us": float(tokens[-4]),
                    "ip_algbw_gbs": float(tokens[-3]),
                    "ip_busbw_gbs": float(tokens[-2]),
                    "ip_wrong": tokens[-1],
                })
            except ValueError:
                continue
    return rows, avg_bus


def cmd_run(args: argparse.Namespace) -> None:
    hosts = parse_hosts(args)
    if args.gpus_per_node <= 0:
        args.gpus_per_node = detect_gpu_count() or 1
        hosts = parse_hosts(args)
    prefix = Path(args.prefix).expanduser().resolve()
    binary = prefix / "nccl-tests" / "build" / args.test
    if not binary.exists():
        raise SystemExit(f"{binary} not found; run `build` first.")

    outdir = prefix / "results"
    outdir.mkdir(parents=True, exist_ok=True)
    hostfile = write_hostfile(hosts, outdir / "hostfile")
    cmd = build_mpirun_cmd(args, hosts, hostfile, binary)

    log(f"Running {args.test} on {len(hosts)} node(s), {sum(h.slots for h in hosts)} ranks")
    log(f"$ {shlex.join(cmd)}")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    assert proc.stdout is not None
    lines: list[str] = []
    for line in proc.stdout:
        lines.append(line)
        sys.stdout.write(line)
    rc = proc.wait()
    output = "".join(lines)

    stamp = subprocess.run(["date", "+%Y%m%d-%H%M%S"], capture_output=True, text=True).stdout.strip()
    base = outdir / f"{args.test}-{len(hosts)}n-{stamp}"
    base.with_suffix(".log").write_text(output)
    rows, avg_bus = parse_results(output)
    if rows:
        with base.with_suffix(".csv").open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    summary = {
        "test": args.test,
        "nodes": [h.name for h in hosts],
        "ranks": sum(h.slots for h in hosts),
        "avg_bus_bandwidth_gbs": avg_bus,
        "peak_bus_bandwidth_gbs": max((float(r["oop_busbw_gbs"]) for r in rows), default=None),
        "exit_code": rc,
    }
    base.with_suffix(".json").write_text(json.dumps({"summary": summary, "rows": rows}, indent=2))
    log(f"Summary: {json.dumps(summary)}")
    log(f"Results saved under {outdir}")

    if rc != 0:
        raise SystemExit(rc)
    if args.min_busbw and (avg_bus is None or avg_bus < args.min_busbw):
        raise SystemExit(f"Avg bus bandwidth {avg_bus} GB/s below threshold {args.min_busbw} GB/s")


def cmd_all(args: argparse.Namespace) -> None:
    if not args.skip_driver:
        cmd_driver(args)
    cmd_install(args)
    cmd_build(args)
    if not cmd_check(args):
        raise SystemExit("Preflight failed; see output above.")
    cmd_run(args)


def add_cluster_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--hosts", help="Comma-separated hostnames/IPs (default: localhost)")
    p.add_argument("--hostfile", help="OpenMPI-style hostfile ('host slots=N'); overrides --hosts")
    p.add_argument("--gpus-per-node", type=int, default=8, help="GPUs (MPI ranks) per node; 0 = auto-detect locally")
    p.add_argument("--prefix", default=str(DEFAULT_PREFIX), help="Install dir (same path on all nodes)")


def add_build_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--ref", default="master", help="nccl-tests git ref (branch/tag/commit)")
    p.add_argument("--cuda-home")
    p.add_argument("--nccl-home")
    p.add_argument("--mpi-home")
    p.add_argument("--gencode", help="NVCC_GENCODE override, e.g. '-gencode=arch=compute_90,code=sm_90'")
    p.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    p.add_argument("--no-sync", dest="sync", action="store_false",
                   help="Do not rsync the build to other hosts (use for shared filesystems)")


def add_driver_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--driver-version", help="Driver branch, e.g. 550 (default: ubuntu-drivers picks one; "
                                            "must match on all nodes)")
    p.add_argument("--driver-source", choices=["ubuntu", "cuda"], default="ubuntu",
                   help="Package source: Ubuntu archive (nvidia-driver-N-server) or NVIDIA CUDA repo")
    p.add_argument("--open-kernel", action="store_true", help="Use the open GPU kernel modules")
    p.add_argument("--force-driver", action="store_true", help="Reinstall even if a working driver is present")
    p.add_argument("--fabric-manager", choices=["auto", "yes", "no"], default="auto",
                   help="nvidia-fabricmanager (needed on NVSwitch/HGX systems); auto = detect")
    p.add_argument("--install-dcgm", action="store_true", help="Install and start DCGM (nvidia-dcgm)")
    p.add_argument("--rdma-userspace", action="store_true",
                   help="Install rdma-core/perftest even if no IB device is detected")
    p.add_argument("--peermem", choices=["auto", "no"], default="auto",
                   help="Load nvidia_peermem (GPUDirect RDMA) when IB/RoCE devices exist")


def add_install_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--skip-nccl", action="store_true", help="Do not apt-install libnccl2/libnccl-dev")
    p.add_argument("--install-cuda-toolkit", action="store_true", help="apt-install cuda-toolkit (provides nvcc)")


def add_run_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--test", default="all_reduce_perf",
                   choices=["all_reduce_perf", "all_gather_perf", "reduce_scatter_perf", "broadcast_perf",
                            "reduce_perf", "alltoall_perf", "sendrecv_perf", "gather_perf", "scatter_perf",
                            "hypercube_perf"])
    p.add_argument("-b", "--begin", default="8", help="Min message size (e.g. 8, 1M)")
    p.add_argument("-e", "--end", default="8G", help="Max message size")
    p.add_argument("-f", "--factor", type=int, default=2, help="Multiplication factor between sizes")
    p.add_argument("-n", "--iters", type=int, default=20)
    p.add_argument("-w", "--warmup", type=int, default=5)
    p.add_argument("--check-data", type=int, default=1, help="Verify results (0/1)")
    p.add_argument("--nccl-debug", default="WARN", choices=["VERSION", "WARN", "INFO", "TRACE"])
    p.add_argument("--socket-ifname", help="NCCL_SOCKET_IFNAME, e.g. eth0 or ^lo,docker")
    p.add_argument("--mpi-ifname", help="Interface for MPI out-of-band/TCP, e.g. eth0")
    p.add_argument("--ib-hca", help="NCCL_IB_HCA, e.g. mlx5 or mlx5_0,mlx5_1")
    p.add_argument("--disable-ib", action="store_true", help="NCCL_IB_DISABLE=1 (force TCP)")
    p.add_argument("--gdr-level", help="NCCL_NET_GDR_LEVEL (e.g. PHB, SYS)")
    p.add_argument("--env", action="append", metavar="KEY=VAL", help="Extra env var to export via mpirun (repeatable)")
    p.add_argument("--extra", help="Extra args appended to the nccl-tests binary")
    p.add_argument("--min-busbw", type=float, default=0.0, help="Fail if avg bus bandwidth (GB/s) is lower")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("driver", help="Install NVIDIA driver and GPU daemons on this host and all --hosts")
    add_cluster_args(p)
    add_driver_args(p)
    p.set_defaults(func=cmd_driver)

    p = sub.add_parser("driver-local", help=argparse.SUPPRESS)
    add_driver_args(p)
    p.set_defaults(func=cmd_driver_local)

    p = sub.add_parser("check", help="Preflight checks")
    add_cluster_args(p)
    p.add_argument("--test", default="all_reduce_perf")
    p.set_defaults(func=lambda a: sys.exit(0 if cmd_check(a) else 1))

    p = sub.add_parser("install", help="Install dependencies on this host and all --hosts")
    add_cluster_args(p)
    add_install_args(p)
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("install-local", help=argparse.SUPPRESS)
    add_install_args(p)
    p.set_defaults(func=cmd_install_local)

    p = sub.add_parser("build", help="Build nccl-tests with MPI")
    add_cluster_args(p)
    add_build_args(p)
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("run", help="Run a benchmark across the cluster")
    add_cluster_args(p)
    add_run_args(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("all", help="driver + install + build + check + run")
    add_cluster_args(p)
    add_driver_args(p)
    p.add_argument("--skip-driver", action="store_true", help="Skip the driver/daemon step")
    add_install_args(p)
    add_build_args(p)
    add_run_args(p)
    p.set_defaults(func=cmd_all)

    args = parser.parse_args()
    try:
        args.func(args)
    except RebootRequired as exc:
        log("Reboot required for the NVIDIA driver to load on: " + ", ".join(exc.hosts))
        log("Reboot those hosts, then re-run this command (the driver step will be skipped once it is active).")
        sys.exit(REBOOT_EXIT_CODE)
    except subprocess.CalledProcessError as exc:
        sys.exit(f"Command failed with exit code {exc.returncode}: {exc.cmd}")


if __name__ == "__main__":
    main()
