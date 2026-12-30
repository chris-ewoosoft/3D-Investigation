"""Stage Python metadata in a Linux volume and keep large CUDA libraries on the host."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

DEPLOY = Path(__file__).resolve().parent
RUNTIME = DEPLOY.parent / "Models/.local-runtime/vllm-0.36.0"
SITE = RUNTIME / "site"


def write_tree(archive: tarfile.TarFile, directory: Path) -> None:
    for entry in os.scandir(directory):
        path = Path(entry.path)
        name = path.relative_to(SITE).as_posix()
        if entry.is_dir(follow_symlinks=False):
            write_tree(archive, path)
            continue
        if not entry.is_file(follow_symlinks=False):
            msg = f"Unexpected entry in wheel installation: {name}"
            raise ValueError(msg)
        member = tarfile.TarInfo(name)
        size = entry.stat().st_size
        if size >= 1024 * 1024:
            member.type = tarfile.SYMTYPE
            member.linkname = "/runtime/site/" + name
            archive.addfile(member)
        else:
            member.size = size
            member.mode = 0o755 if name.startswith("bin/") or "/bin/" in name else 0o644
            with path.open("rb") as stream:
                archive.addfile(member, stream)


def link_cuda(docker: str, name: str, image: str) -> None:
    """FlashInfer's JIT uses the toolkit layout while CUDA wheels ship only lib/*.so.13."""
    subprocess.run(  # noqa: S603 -- fixed image, mount and linker paths
        [docker, "run", "--rm", "--network", "none", "--entrypoint", "sh",
         "--mount", f"type=volume,source={name},target=/opt/site", image, "-ec",
         "cd /opt/site/nvidia/cu13 && test -f lib/libcudart.so.13 && "
         "ln -sfn lib lib64 && ln -sfn libcudart.so.13 lib/libcudart.so && "
         "echo 'int main() {return 0;}' | c++ -x c++ - -Llib64 -lcudart -o /tmp/check"],
        check=True, timeout=60,
    )


def main() -> None:
    docker = shutil.which("docker")
    if not docker:
        msg = "Missing Docker executable"
        raise SystemExit(msg)
    digest = hashlib.sha256((DEPLOY / "vllm-linux.lock").read_bytes()).hexdigest()
    name = "qt-ai-site-" + digest[:12]
    image = "qt-ai-vllm:0.36.0-" + digest[:12]
    if (RUNTIME / "installed.sha256").read_text(encoding="ascii").strip() != digest:
        msg = "Incomplete vLLM installation"
        raise SystemExit(msg)
    # The exported volume is read-only during inference. Only this installer
    # starts the fixed extraction command against our own versioned volume.
    command = [docker, "run", "--rm", "-i", "--network", "none", "--entrypoint", "tar",
               "--mount", f"type=volume,source={name},target=/opt/site", image, "-xf", "-", "-C", "/opt/site"]
    with subprocess.Popen(command, stdin=subprocess.PIPE) as child:  # noqa: S603 -- fixed argv
        with child.stdin as pipe, tarfile.open(mode="w|", fileobj=pipe, bufsize=1024 * 1024) as archive:
            write_tree(archive, SITE)
        if child.wait():
            msg = "Could not stage vLLM site"
            raise SystemExit(msg)
    link_cuda(docker, name, image)
    print(f"Prepared Linux package volume {name}")


if __name__ == "__main__":
    main()
