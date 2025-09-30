import json, os, tempfile, time, traceback
from pathlib import Path
from typing import Dict, Optional

import docker
from fastapi import FastAPI, HTTPException, status
from pydantic import BaseModel, Field

from docker.errors import ImageNotFound, APIError

# import dotenv
from dotenv import load_dotenv

load_dotenv()


DOCKERHUB_USERNAME = os.getenv("DOCKERHUB_USERNAME")  # optional
DOCKERHUB_PASSWORD = os.getenv("DOCKERHUB_PASSWORD")  # optional (or token)
# -------------------------------
# Config
# -------------------------------
DOCKER_IMAGE = os.getenv(
    "RUNNER_IMAGE", "python-runner:3.12-slim"
)  # build this image once (see Dockerfile below)
DOCKER_IMAGE = (
    DOCKERHUB_USERNAME + "/" + DOCKER_IMAGE if DOCKERHUB_USERNAME else DOCKER_IMAGE
)
CPU_QUOTA_US = int(
    os.getenv("CPU_QUOTA_US", "100000")
)  # 100000 = 1 CPU; use 50000 for ~0.5 CPU
MEM_LIMIT = os.getenv("MEM_LIMIT", "512m")
PIDS_LIMIT = int(os.getenv("PIDS_LIMIT", "256"))
MAX_OUTPUT_BYTES = int(
    os.getenv("MAX_OUTPUT_BYTES", str(2 * 1024 * 1024))
)  # 2MB cap on returned logs


def _ensure_image(client: docker.DockerClient, image: str) -> None:
    """
    Make sure `image` exists locally; if not, pull it (optionally with auth).
    """
    try:
        client.images.get(image)
        return  # already present
    except ImageNotFound:
        pass  # pull below

    auth_config = None
    if DOCKERHUB_USERNAME and DOCKERHUB_PASSWORD:
        auth_config = {"username": DOCKERHUB_USERNAME, "password": DOCKERHUB_PASSWORD}

    try:
        # Pull `repo[:tag]` as-is; Docker SDK is fine with either format.
        client.images.pull(image, auth_config=auth_config)
    except APIError as e:
        # Helpful error for common cases (private image / bad creds / rate limits)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to pull image '{image}' from registry: {e.explanation or str(e)}",
        )


# -------------------------------
# API models
# -------------------------------
class RunRequest(BaseModel):
    code: str = Field(..., description="Python source to execute")
    stdin: Optional[str] = Field(
        None, description="String passed to stdin of the script"
    )
    env: Dict[str, str] = Field(
        default_factory=dict,
        description="Extra environment variables for the container",
    )
    timeout_sec: int = Field(20, ge=1, le=300, description="Hard timeout (seconds)")


class RunResponse(BaseModel):
    status: str
    exit_code: int
    timed_out: bool
    duration_ms: int
    stdout: str
    stderr: str


# -------------------------------
# FastAPI
# -------------------------------
app = FastAPI(title="Python Code Runner", version="1.0")


@app.get("/health")
def health():
    return {"ok": True}


def _write_temp_files(code: str, stdin: Optional[str]) -> str:
    workdir = tempfile.mkdtemp()
    Path(workdir, "main.py").write_text(code, encoding="utf-8")
    # ensure container user can traverse/bind
    os.chmod(workdir, 0o755)
    if stdin is not None:
        Path(workdir, "stdin.txt").write_text(stdin, encoding="utf-8")
    return workdir


def _truncate_bytes(b: bytes, cap: int) -> bytes:
    return b if len(b) <= cap else b[:cap] + b"\n...<truncated>...\n".encode()


@app.post("/run-python", response_model=RunResponse)
def run_python(req: RunRequest):
    # prepare workspace
    workdir = _write_temp_files(req.code, req.stdin)
    client = docker.from_env()

    _ensure_image(client, DOCKER_IMAGE)

    # command: run the user script; if stdin provided, pipe it
    # Entrypoint in image is "python", so we call "python /work/main.py"
    command = ["/work/main.py"]  # ENTRYPOINT already runs python

    env = req.env.copy()
    # harden Python a bit (no .pyc writing, unbuffered)
    env.update({"PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"})

    container = None
    t0 = time.time()
    try:
        container = client.containers.run(
            DOCKER_IMAGE,
            command=command,
            detach=True,
            environment=env,
            volumes={workdir: {"bind": "/work", "mode": "ro"}},  # mount code read-only
            network_mode="none",  # no network
            read_only=True,  # read-only root FS
            mem_limit=MEM_LIMIT,
            pids_limit=PIDS_LIMIT,
            cpu_quota=CPU_QUOTA_US,
            stdout=True,
            stderr=True,
            cap_drop=["ALL"],
            user="1000:1000",  # non-root inside container (created in image)
            working_dir="/work",
        )

        # If stdin was provided, copy it in and run via python reading file — simplest is to let code open('stdin.txt').
        # If you want true STDIN, you can attach and stream; here we keep it simple.

        # wait with timeout; if it hits the deadline, kill
        try:
            result = container.wait(timeout=req.timeout_sec)
            exit_code = int(result.get("StatusCode", 137))
            logs = container.logs(stdout=True, stderr=True)
        except Exception:
            # timeout or wait error -> stop/kill
            try:
                container.stop(timeout=1)
            except Exception:
                pass
            try:
                container.kill()
            except Exception:
                pass
            exit_code = 124  # convention for timeout
            logs = container.logs(stdout=True, stderr=True)

        duration_ms = int((time.time() - t0) * 1000)

        # Split combined logs into stdout/stderr to be nice: use separate calls
        raw_out = _truncate_bytes(
            container.logs(stdout=True, stderr=False), MAX_OUTPUT_BYTES
        )
        raw_err = _truncate_bytes(
            container.logs(stdout=False, stderr=True), MAX_OUTPUT_BYTES
        )

        # Fallback if above returns empty but combined has data
        if not raw_out and not raw_err and logs:
            logs = _truncate_bytes(logs, MAX_OUTPUT_BYTES)
            raw_out = logs

        timed_out = exit_code == 124
        return RunResponse(
            status="ok" if exit_code == 0 and not timed_out else "error",
            exit_code=exit_code,
            timed_out=timed_out,
            duration_ms=duration_ms,
            stdout=raw_out.decode(errors="replace"),
            stderr=raw_err.decode(errors="replace"),
        )

    except docker.errors.ImageNotFound as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Runner image not found: {DOCKER_IMAGE}",
        )
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to run code: {e}",
        )
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except Exception:
                pass
        # best-effort cleanup of temp dir
        try:
            for p in Path(workdir).glob("*"):
                p.unlink(missing_ok=True)
            Path(workdir).rmdir()
        except Exception:
            pass
