"""Run the lab on local Docker Desktop. No inherited host mounts, ports or PT tokens."""

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path


def docker(*args, data=None, timeout=30):
    return subprocess.run(
        ["docker", "--context", "desktop-linux", *args],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        check=True,
    ).stdout


def run(dual, pack=False, handoff=False, maintenance=None):
    base = [
        "--rm",
        "--pull=never",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,mode=1777,size=96m",
        "--user",
        "1000:1000",
        "--cap-drop=ALL",
        "--security-opt",
        "no-new-privileges",
        "--log-driver=local",
    ]
    tag = "qbittorrentofficial/qbittorrent-nox:latest"
    image = docker("image", "inspect", tag, "--format", "{{.Id}}").decode().strip()
    base_tag = os.getenv("COLA2_LAB_BASE", "cola2-local:stage10")
    if not re.fullmatch(r"cola2-local:[a-z0-9_.-]+", base_tag):
        raise ValueError("expected a local Cola lab image")
    client = (
        docker("image", "inspect", base_tag, "--format", "{{.Id}}").decode().strip()
    )
    if maintenance:
        assert Path("cola2/migrations/006_maintenance.sql").is_file()
        base = base[:3] + base[5:]
        client = (
            docker(
                "build",
                "--network=none",
                "-q",
                "-f",
                "-",
                ".",
                data=f"FROM {base_tag}\nCOPY cola2/ cola2/\nCOPY web/dist/ web/dist/\n".encode(),
            )
            .decode()
            .strip()
        )
        assert re.fullmatch("sha256:[0-9a-f]{64}", client)
    cid = (
        docker(
            "run",
            "-d",
            *base,
            *(["--volume", "/tmp"] if maintenance else []),
            "--network",
            "none",
            "--add-host",
            "harbor.example.org:127.0.0.1",
            "--add-host",
            "haven.example.org:127.0.0.1",
            "-e",
            "HOME=/tmp",
            "--entrypoint",
            "/usr/bin/qbittorrent-nox",
            image,
            "--confirm-legal-notice",
            "--webui-port=18080",
            "--torrenting-port=17001",
        )
        .decode()
        .strip()
    )
    if not re.fullmatch("[0-9a-f]{64}", cid):
        raise RuntimeError("unexpected container")
    try:
        assert (
            docker("inspect", "-f", "{{.HostConfig.NetworkMode}}", cid).strip()
            == b"none"
        )
        for _ in range(40):
            logs = docker("logs", cid)
            match = re.search(rb"temporary password.+?:\s*([^\s]+)", logs, re.I)
            if match:
                break
            time.sleep(0.25)
        if not match:
            raise RuntimeError("ephemeral WebUI did not initialize")
        script = Path(__file__).with_name("qb_client.py").read_bytes()
        # Send temporary session material over stdin only. Avoid shell interpolation.
        try:
            output = docker(
                "run",
                "-i",
                *base,
                "--network",
                "container:" + cid,
                *(["--volumes-from", cid] if maintenance else []),
                "--entrypoint",
                "python",
                client,
                "-B",
                "-u",
                "-c",
                "import sys; password=sys.stdin.buffer.readline().strip().decode();exec(compile(sys.stdin.buffer.read(),'qb_client.py','exec'),{'__name__':'__main__','PASSWORD':password})",
                data=match[1]
                + b"\n"
                + (b"DUAL=True\n" if dual else b"DUAL=False\n")
                + (b"PACK=True\n" if pack else b"")
                + (b"HANDOFF=True\n" if handoff else b"")
                + (
                    ("MAINTENANCE=" + repr(maintenance) + "\n").encode()
                    if maintenance
                    else b""
                )
                + script,
                timeout=130,
            )
        except subprocess.CalledProcessError as exc:
            print(
                exc.output.replace(match[1], b"[redacted]").decode(errors="replace")[
                    -1800:
                ]
            )
            raise RuntimeError("isolated client failed") from None
        proof = json.loads(output.splitlines()[-1])
        if maintenance:
            assert proof["confirmed"] and proof["adds"] == 1
            proof.update(network="none", qb_image=image, v2_image=client)
        else:
            verify(cid, proof, pack, handoff, image, client)
    finally:
        stop(cid)
    print(json.dumps(dict(proof, removed=True), indent=2))


def verify(cid, proof, pack, handoff, image, client):
    digest = (
        docker(
            "exec",
            cid,
            "sh",
            "-ec",
            "cd /tmp/receive; cat */*S01E08.mkv */*S01E09.mkv | sha256sum"
            if pack
            else 'cd /tmp/receive; set -- */Harbor.S01E08.1080p.mkv; test "$#" -eq 1; sha256sum "$1"',
        )
        .split()[0]
        .decode()
    )
    assert digest == proof["expected_sha256"]
    if handoff:
        second = (
            docker(
                "exec",
                cid,
                "sh",
                "-ec",
                "cd /tmp/receive; cat */*S01E11.mkv */*S01E12.mkv | sha256sum",
            )
            .split()[0]
            .decode()
        )
        assert second == proof["handoff"]["replacement_sha256"]
        proof["handoff"]["file_verified"] = True
    proof.update(file_verified=True, network="none", qb_image=image, v2_image=client)


def stop(cid):
    docker("stop", "-t", "5", cid)
    for _ in range(30):
        if not docker("ps", "-aq", "--no-trunc", "--filter", "id=" + cid).strip():
            break
        time.sleep(0.2)
    else:
        raise RuntimeError("container removal pending")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--isolated", action="store_true", required=True)
    parser.add_argument("--dual", action="store_true")
    parser.add_argument("--pack", action="store_true")
    parser.add_argument("--handoff", action="store_true")
    parser.add_argument(
        "--maintenance",
        choices=(
            "single",
            "pack",
            "refill",
            "shared-single",
            "shared-pack",
            "reclaim-single",
            "reclaim-pack",
        ),
    )
    args = parser.parse_args()
    if args.maintenance:
        run(
            False,
            args.maintenance in ("pack", "shared-pack", "reclaim-pack"),
            False,
            args.maintenance,
        )
        raise SystemExit
    run(args.dual or args.pack or args.handoff, args.pack or args.handoff, args.handoff)
