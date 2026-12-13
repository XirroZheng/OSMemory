"""Build private, service-free readers on Ubuntu. No sudo or package installation."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import urllib.request

HERE = Path(__file__).resolve().parent


def download(url, target, sha256):
    subprocess.run(["curl", "-fsSL", "--retry", "2", "--max-time", "180",
                    "-o", target, url], check=True)
    with target.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != sha256:
            raise RuntimeError(f"checksum mismatch for {url}")


def unpack(directory, package):
    metadata = subprocess.check_output(["apt-cache", "show", package], text=True)
    info = dict(line.split(": ", 1) for line in metadata.split("\n\n")[0].splitlines()
                if ": " in line and not line.startswith(" "))
    dest = directory / (package + ".deb")
    print("Fetching", package, info["Version"], flush=True)
    download("https://archive.ubuntu.com/ubuntu/" + info["Filename"], dest, info["SHA256"])
    subprocess.run(["dpkg-deb", "-x", dest, directory / "sysroot"], check=True)


def get_go(directory):
    if shutil.which("go"):
        return shutil.which("go")
    with urllib.request.urlopen("https://go.dev/dl/?mode=json", timeout=30) as response:
        listing = json.load(response)
    package = next(f for version in listing if version["stable"] for f in version["files"]
                   if f["os"] == "linux" and f["arch"] == "amd64" and f["kind"] == "archive")
    archive = directory / "go.tar.gz"
    print("Fetching", package["filename"], flush=True)
    download("https://go.dev/dl/" + package["filename"], archive, package["sha256"])
    subprocess.run(["tar", "-C", directory, "-xf", archive], check=True)
    return str(directory / "go/bin/go")


def build_pcp(directory, out):
    import re
    source = directory / "sysroot/usr"
    lib = source / "lib"
    pcp = lib / "pcp"
    out.mkdir(parents=True, exist_ok=True)
    for item in ("libpcp.so.4", "libpcp_pmda.so.3"):
        shutil.copy2(lib / item, out / item)
    shutil.copy2(directory / "sysroot/etc/pcp.conf", out / "pcp.conf")
    shutil.copy2(pcp / "bin/pmcpp", out / "pmcpp")
    branches, sections = [], []
    for module in ("linux", "proc"):
        dest = out / module
        dest.mkdir(exist_ok=True)
        for item in (f"pmda_{module}.so", "help.dir", "help.pag"):
            shutil.copy2(pcp / "pmdas" / module / item, dest / item)
        raw = (pcp / "pmns" / f"root_{module}").read_text()
        raw = re.sub(r"/\*.*?\*/", "", raw, flags=re.S)
        raw = re.sub(r"(?m)^#.*", "", raw).replace("PROC:", "3:")
        match = re.search(r"root\s*\{([^}]*)\}", raw)
        branches.append(match[1])
        sections.append(raw[match.end():])
    (out / "pmns").write_text("root {\n" + "\n".join(branches) + "}\n" + "\n".join(sections))
    subprocess.run(["gcc", "-O2", "-Wall", "-I", source / "include", HERE / "pcp_reader.c",
                    "-L", lib, "-lpcp", "-o", out / "pcp-reader"], check=True)


def main():
    with tempfile.TemporaryDirectory(prefix="osmem-build-") as tmp:
        directory = Path(tmp)
        for package in ("libpcp4", "libpcp-pmda3", "pcp-conf", "libpcp4-dev", "pcp"):
            unpack(directory, package)
        out = directory / "runtime"
        build_pcp(directory, out)
        go = get_go(directory)
        env = dict(os.environ, GOOS="linux", CGO_ENABLED="0", GOMAXPROCS="4",
                   GOCACHE=str(directory / "gocache"), GOMODCACHE=str(directory / "gomod"))
        subprocess.run([go, "build", "-mod=readonly", "-trimpath", "-ldflags=-s",
                        "-o", out / "node", "."], cwd=HERE / "node", env=env, check=True)
        dest = HERE / "_runtime"
        if dest.exists():
            raise FileExistsError(f"move the previous runtime aside before rebuilding: {dest}")
        shutil.copytree(out, dest)
        print("Run python3 -m collection discover from the project root.")


if __name__ == "__main__":
    main()
