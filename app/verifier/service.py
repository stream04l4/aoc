"""Controlled Host Candidate Verifier Service over Unix Domain Socket (V5.5).

Deploys `evo/auto` commits inside an ephemeral, tightly sandboxed Docker
container backed by an isolated PostgreSQL schema (`aoc_inst_vfy_*`), probes
health & APIs, executes real autonomous cycle(s) against the configured LLM,
scans container logs for tracebacks, and performs zero-residual teardown.

NEVER exposes host root, sudo, or `/var/run/docker.sock` into AOC containers.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import quote_plus

import httpx
import yaml
from fastapi import Depends, FastAPI, Header, HTTPException
from sqlalchemy import text

from app.core.config import PROJECT_ROOT, get_settings
from app.evolution.constitution_guard import CONSTITUTIONAL_FILES, is_hard_locked_path
from app.evolution.womb_evaluator import (
    WOMB_HARD_LOCKED_EXACT,
    compare_womb_vs_parent,
    compute_womb_fitness,
    is_womb_hard_locked,
    run_womb_salted_trial,
    scan_logs_for_fatal_errors,
    verify_extended_blank_slate,
)
from app.observability.logging import configure_logging, get_logger
from app.perception.interfaces import utcnow
from app.runner.service import bind_uds_socket_0660
from app.storage.database import Database
from app.verifier.protocol import (
    CleanupOrphansResponse,
    VerifyCandidateRequest,
    VerifyCandidateResponse,
    VerifyCheckItem,
    VerifierHealthResponse,
    WombAbortResponse,
    WombPromoteRequest,
    WombPromoteResponse,
    WombRollbackRequest,
    WombRollbackResponse,
    WombRunTrialRequest,
    WombStartRequest,
    WombStartResponse,
    WombStatusResponse,
    WombTrialResponse,
    is_valid_embryo_key,
    is_valid_rollback_tag,
    is_valid_verify_container,
    is_valid_verify_schema,
    is_valid_womb_container,
    is_valid_womb_schema,
)

logger = get_logger("aoc.verifier.service")

_HEALTHY_CYCLE_OUTCOMES: frozenset[str] = frozenset(
    {"SUCCEEDED", "COMPLETED", "NO_ACTION", "IDLE", "DEFERRED", "IN_FLIGHT"}
)
_REBUILD_TRIGGER_FILES: frozenset[str] = frozenset(
    {"pyproject.toml", "uv.lock", "Dockerfile", "docker/entrypoint.sh"}
)
_VERIFY_DIR_RE = re.compile(r"^verify-[0-9a-f]{8}$")
_WOMB_DIR_RE = re.compile(r"^womb-[0-9a-f]{8}$")
_TRACEBACK_RE = re.compile(r"(?:Traceback \(most recent call last\):|\bCRITICAL\b)")


def _default_free_disk_ratio(path: Path) -> float:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    return float(usage.free) / float(max(1, usage.total))


def _load_env_file(env_path: Path) -> dict[str, str]:
    if not env_path.is_file():
        return {}
    out: dict[str, str] = {}
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _pick_free_local_port(port_start: int, port_end: int) -> int:
    for port in range(int(port_start), int(port_end) + 1):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
        finally:
            sock.close()
    raise RuntimeError(f"No free local verifier ports available in {port_start}-{port_end}")


def _scan_logs_for_errors(logs_text: str) -> tuple[bool, list[str]]:
    if not logs_text:
        return True, []
    bad_lines: list[str] = []
    lines = logs_text.splitlines()
    for idx, line in enumerate(lines):
        if _TRACEBACK_RE.search(line):
            snippet = " | ".join(lines[idx : idx + 3])[:300]
            bad_lines.append(snippet)
            if len(bad_lines) >= 8:
                break
    return len(bad_lines) == 0, bad_lines


def _write_staging_agents_yaml(src_agents_yaml: Path, dst_path: Path) -> Path:
    """Write an ephemeral staging agents.yaml with all CLI agents disabled and MCP servers intact."""
    loaded = yaml.safe_load(src_agents_yaml.read_text(encoding="utf-8"))
    data: dict[str, Any] = dict(loaded) if isinstance(loaded, dict) else {}
    agents_list = data.get("agents")
    if isinstance(agents_list, list):
        data["agents"] = [
            {**entry, "enabled": False} if isinstance(entry, dict) else entry
            for entry in agents_list
        ]
    dst_path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return dst_path


class CandidateVerifierManager:
    """Manages ephemeral candidate deployment, live verification, and zero-residual cleanup."""

    def __init__(
        self,
        *,
        verifier_id: str = "host-verifier-1",
        socket_path: str = "/run/aoc-verifier/verifier.sock",
        repo_root: str | Path = PROJECT_ROOT,
        instances_root: str | Path = "/home/ubuntu/aoc-instances",
        docker_image: str = "aoc-aoc:latest",
        docker_network: str = "aoc_default",
        port_start: int = 9211,
        port_end: int = 9219,
        min_free_disk_ratio: float = 0.15,
        auth_token: str = "",
        pg_host_db_url: str = "",
        pg_user: str = "",
        pg_password: str = "",
        pg_db: str = "",
        admin_key: str = "",
        disk_free_ratio_fn: Callable[[Path], float] | None = None,
        git_fn: Callable[[Path, list[str]], Awaitable[tuple[int, str, str]] | tuple[int, str, str]] | None = None,
        docker_fn: Callable[[list[str]], Awaitable[tuple[int, str, str]] | tuple[int, str, str]] | None = None,
        http_client_factory: Callable[..., httpx.AsyncClient] | None = None,
        schema_drop_fn: Callable[[str], Awaitable[bool] | bool] | None = None,
        schema_exists_fn: Callable[[str], Awaitable[bool] | bool] | None = None,
        schema_list_fn: Callable[[], Awaitable[list[str]] | list[str]] | None = None,
        port_allocator_fn: Callable[[int, int], int] | None = None,
        blank_slate_verify_fn: Callable[..., Awaitable[Any] | Any] | None = None,
        cmd_fn: Callable[[Path, list[str]], Awaitable[tuple[int, str, str]] | tuple[int, str, str]] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        clock_fn: Callable[[], float] | None = None,
        womb_state_path: str | Path | None = None,
        prod_base_url: str = "http://127.0.0.1:9200",
    ) -> None:
        self.verifier_id = verifier_id
        self.socket_path = socket_path
        self.repo_root = Path(repo_root).resolve()
        self.instances_root = Path(instances_root).resolve()
        self.docker_image = docker_image
        self.docker_network = docker_network
        self.port_start = int(port_start)
        self.port_end = int(port_end)
        self.min_free_disk_ratio = float(min_free_disk_ratio)

        env_file_vals = _load_env_file(self.repo_root / ".env")
        self.auth_token = (
            auth_token
            or os.environ.get("AOC_VERIFIER__AUTH_TOKEN")
            or os.environ.get("AOC_API__INTERNAL_TOKEN")
            or env_file_vals.get("AOC_VERIFIER__AUTH_TOKEN")
            or env_file_vals.get("AOC_API__INTERNAL_TOKEN")
            or ""
        )
        self.admin_key = (
            admin_key
            or os.environ.get("AOC_API__ADMIN_KEY")
            or env_file_vals.get("AOC_API__ADMIN_KEY")
            or ""
        )
        self.pg_user = pg_user or os.environ.get("POSTGRES_USER") or env_file_vals.get("POSTGRES_USER") or "aoc"
        self.pg_password = (
            pg_password
            or os.environ.get("POSTGRES_PASSWORD")
            or env_file_vals.get("POSTGRES_PASSWORD")
            or "aoc_local_dev"
        )
        self.pg_db = pg_db or os.environ.get("POSTGRES_DB") or env_file_vals.get("POSTGRES_DB") or "aoc"
        self.pg_host_db_url = pg_host_db_url or (
            f"postgresql+asyncpg://{quote_plus(self.pg_user)}:{quote_plus(self.pg_password)}"
            f"@127.0.0.1:5433/{self.pg_db}"
        )

        self._disk_free_ratio_fn = disk_free_ratio_fn or _default_free_disk_ratio
        self._git_fn = git_fn or self._default_git
        self._docker_fn = docker_fn or self._default_docker
        self._http_client_factory = http_client_factory
        self._schema_drop_fn = schema_drop_fn or self._default_schema_drop
        self._schema_exists_fn = schema_exists_fn or self._default_schema_exists
        self._schema_list_fn = schema_list_fn or self._default_schema_list
        self._port_allocator_fn = port_allocator_fn or _pick_free_local_port
        self._blank_slate_verify_fn = blank_slate_verify_fn
        self._cmd_fn = cmd_fn or self._default_cmd
        self._sleep_fn = sleep_fn or asyncio.sleep
        self._clock_fn = clock_fn or time.monotonic
        self._prod_base_url = prod_base_url.rstrip("/")

        self._lock = asyncio.Lock()
        self._womb_lock = asyncio.Lock()
        self._total_verifications = 0
        self._active_womb_key: str | None = None
        self._womb_records: dict[str, dict[str, Any]] = {}
        self._watchdog_tasks: dict[str, asyncio.Task[Any]] = {}
        self._womb_state_path = (
            Path(womb_state_path)
            if womb_state_path is not None
            else (
                Path("/var/lib/aoc-verifier/womb_state.json")
                if Path("/var/lib/aoc-verifier").is_dir()
                else (self.instances_root / "womb_state.json")
            )
        )
        self._telegram_bot_token = (
            os.environ.get("AOC_TELEGRAM__BOT_TOKEN")
            or env_file_vals.get("AOC_TELEGRAM__BOT_TOKEN")
            or ""
        )
        self._telegram_chat_id = (
            os.environ.get("AOC_TELEGRAM__ALLOWED_CHAT_IDS", "")
            or env_file_vals.get("AOC_TELEGRAM__ALLOWED_CHAT_IDS", "")
        )

    @staticmethod
    async def _maybe_await(val: Any) -> Any:
        if hasattr(val, "__await__"):
            return await val
        return val

    def _make_http_client(self, timeout: float = 15.0) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory(timeout=timeout)
        return httpx.AsyncClient(timeout=timeout)

    def _container_db_url(self) -> str:
        return (
            f"postgresql+asyncpg://{quote_plus(self.pg_user)}:{quote_plus(self.pg_password)}"
            f"@aoc-postgres:5432/{self.pg_db}"
        )

    async def _default_git(self, cwd: Path, args: list[str]) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-c",
            "safe.directory=*",
            "-C",
            str(cwd),
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=45.0)
        return proc.returncode or 0, out_b.decode("utf-8", errors="replace"), err_b.decode("utf-8", errors="replace")

    async def _default_docker(self, args: list[str]) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=240.0)
        return proc.returncode or 0, out_b.decode("utf-8", errors="replace"), err_b.decode("utf-8", errors="replace")

    async def _default_cmd(self, cwd: Path, cmd_args: list[str]) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            *cmd_args,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=300.0)
        return proc.returncode or 0, out_b.decode("utf-8", errors="replace"), err_b.decode("utf-8", errors="replace")

    async def _default_schema_drop(self, schema_name: str) -> bool:
        if not (is_valid_verify_schema(schema_name) or is_valid_womb_schema(schema_name)):
            raise PermissionError(f"Refusing to drop non-verifier/womb schema: {schema_name}")
        db = Database(self.pg_host_db_url)
        try:
            async with db.engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
            return True
        finally:
            await db.dispose()

    async def _default_schema_exists(self, schema_name: str) -> bool:
        if not (is_valid_verify_schema(schema_name) or is_valid_womb_schema(schema_name)):
            return False
        db = Database(self.pg_host_db_url)
        try:
            async with db.engine.connect() as conn:
                row = (
                    await conn.execute(
                        text("SELECT 1 FROM information_schema.schemata WHERE schema_name = :schema"),
                        {"schema": schema_name},
                    )
                ).scalar_one_or_none()
                return row is not None
        finally:
            await db.dispose()

    async def _default_schema_list(self) -> list[str]:
        db = Database(self.pg_host_db_url)
        try:
            async with db.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT schema_name FROM information_schema.schemata "
                            "WHERE schema_name LIKE 'aoc_inst_vfy_%' OR schema_name LIKE 'aoc_womb_%'"
                        )
                    )
                ).fetchall()
            return [
                str(r[0])
                for r in rows
                if is_valid_verify_schema(str(r[0])) or is_valid_womb_schema(str(r[0]))
            ]
        finally:
            await db.dispose()

    def build_docker_run_args(
        self,
        *,
        hex8: str,
        container_name: str,
        db_schema: str,
        wt_dir: Path,
        ws_dir: Path,
        api_port: int,
        staging_agents_yaml: Path | None = None,
    ) -> list[str]:
        """Construct ephemeral, non-privileged `docker run` arguments reusing parent image."""
        if not is_valid_verify_container(container_name):
            raise ValueError(f"Invalid verify container_name: {container_name}")
        if not is_valid_verify_schema(db_schema):
            raise ValueError(f"Invalid verify db_schema: {db_schema}")

        args: list[str] = [
            "run",
            "-d",
            "--name",
            container_name,
            "--label",
            "aoc.role=candidate_verifier",
            "--label",
            f"aoc.verify_id=vfy_{hex8}",
            "--network",
            self.docker_network,
            "--memory",
            "1024m",
            "--cpus",
            "1.5",
            "-p",
            f"127.0.0.1:{api_port}:9200",
        ]
        env_file = self.repo_root / ".env"
        if env_file.is_file():
            args.extend(["--env-file", str(env_file)])

        # Strictly mount candidate code RO + isolated workspace RW (NEVER docker.sock or runner.sock)
        args.extend(
            [
                "-v",
                f"{wt_dir / 'app'}:/app/app:ro",
                "-v",
                f"{wt_dir / 'config'}:/app/config:ro",
            ]
        )
        if staging_agents_yaml is not None:
            args.extend(["-v", f"{staging_agents_yaml}:/app/config/agents.yaml:ro"])
        args.extend(
            [
                "-v",
                f"{wt_dir / 'migrations'}:/app/migrations:ro",
                "-v",
                f"{wt_dir / 'main.py'}:/app/main.py:ro",
                "-v",
                f"{ws_dir}:{ws_dir}",
            ]
        )
        emb_cache = self.repo_root / ".cache" / "embeddings"
        if emb_cache.exists():
            args.extend(["-v", f"{emb_cache}:/app/.cache/embeddings:ro"])

        isolated_envs = {
            "AOC_ORGANISM__NAME": f"AOC-VFY-{hex8}",
            "AOC_DATABASE__URL": self._container_db_url(),
            "AOC_DATABASE__SCHEMA_NAME": db_schema,
            "AOC_API__HOST": "0.0.0.0",
            "AOC_ENABLE_SCHEDULER": "false",
            "AOC_RUNNER__ENABLED": "false",
            "AOC_MEMORY__PROVIDER": "none",
            "AOC_MEMORY__EMBEDDING_ENDPOINT": "http://127.0.0.1:9200/v1",
            "AOC_EMBEDDING__PROVIDER": "local_onnx",
            "AOC_TELEGRAM__ENABLED": "false",
            "AOC_TELEGRAM__POLLING_ENABLED": "false",
            "AOC_SOCIAL__ENABLED": "false",
            "AOC_VERIFIER__ENABLED": "false",
            "AOC_KERNEL_V3__SELF_EDIT_ENABLED": "false",
            "AOC_KERNEL_V3__SELF_EDIT_DEPLOY_VERIFY_ENABLED": "false",
            "AOC_RUNTIME__MAX_WAIT_PER_CYCLE_SECONDS": "60",
            "AOC_KERNEL_V3__MAX_BRAIN_RESEARCH_MCP_CALLS": "2",
            "AOC_KERNEL_V3__WORLD_POLL_ON_PERCEIVE": "false",
            "AOC_KERNEL_V3__SEARXNG_URL": "http://aoc-searxng:8080",
            "AOC_KERNEL_V3__AFFECT_ENABLED": "true",
            "AOC_KERNEL_V3__SKILL_RUNTIME_ENABLED": "true",
            "AOC_KERNEL_V3__SKILL_FIRST_PLANNING_ENABLED": "true",
            "AOC_KERNEL_V3__SKILL_MCP_BRIDGE_ENABLED": "true",
            "AOC_KERNEL_V3__PLAYBOOKS_ENABLED": "true",
            "AOC_KERNEL_V3__OPEN_PUBLIC_PERCEPTION_ENABLED": "true",
            "AOC_KERNEL_V3__INVESTIGATIONS_ENABLED": "true",
            "AOC_KERNEL_V3__BRAIN_RESEARCH_ENABLED": "true",
            "AOC_KERNEL_V3__INTEREST_PORTFOLIO_ENABLED": "true",
            "AOC_KERNEL_V3__REPRODUCTION_QUALITY_SCORING_ENABLED": "true",
            "AOC_GOVERNANCE__WORKSPACE_ROOT": str(ws_dir),
        }
        for k, v in isolated_envs.items():
            args.extend(["-e", f"{k}={v}"])
        args.append(self.docker_image)
        return args

    async def health(self) -> VerifierHealthResponse:
        docker_ok = False
        try:
            rc, _, _ = await self._maybe_await(self._docker_fn(["version", "--format", "{{.Server.Version}}"]))
            docker_ok = rc == 0
        except Exception:
            docker_ok = False

        free_ratio: float | None = None
        try:
            free_ratio = round(float(self._disk_free_ratio_fn(self.instances_root)), 4)
        except Exception:
            free_ratio = None

        return VerifierHealthResponse(
            status="ok" if docker_ok else "degraded",
            verifier_id=self.verifier_id,
            socket_path=self.socket_path,
            docker_available=docker_ok,
            busy=self._lock.locked(),
            free_disk_ratio=free_ratio,
            min_free_disk_ratio=self.min_free_disk_ratio,
            instances_root=str(self.instances_root),
            docker_image=self.docker_image,
            total_verifications=self._total_verifications,
        )

    async def _teardown_candidate(
        self,
        *,
        container_name: str,
        db_schema: str,
        wt_dir: Path | None,
        base_dir: Path | None,
    ) -> tuple[bool, list[str]]:
        errors: list[str] = []

        if container_name and is_valid_verify_container(container_name):
            try:
                rc, _, err = await self._maybe_await(self._docker_fn(["rm", "-f", container_name]))
                if rc != 0 and "no such container" not in err.lower():
                    errors.append(f"docker rm -f failed: {err.strip() or rc}")
            except Exception as exc:
                errors.append(f"docker rm -f error: {exc}")

        if db_schema and is_valid_verify_schema(db_schema):
            try:
                dropped = bool(await self._maybe_await(self._schema_drop_fn(db_schema)))
                if not dropped:
                    errors.append(f"schema drop returned False: {db_schema}")
                elif bool(await self._maybe_await(self._schema_exists_fn(db_schema))):
                    errors.append(f"residual schema still exists: {db_schema}")
            except Exception as exc:
                errors.append(f"schema drop error: {exc}")

        if wt_dir is not None and wt_dir.exists():
            try:
                await self._maybe_await(self._git_fn(self.repo_root, ["worktree", "remove", "--force", str(wt_dir)]))
            except Exception as exc:
                errors.append(f"git worktree remove error: {exc}")
        try:
            await self._maybe_await(self._git_fn(self.repo_root, ["worktree", "prune"]))
        except Exception:
            pass

        if base_dir is not None:
            resolved_base = base_dir.resolve()
            if self.instances_root in resolved_base.parents and _VERIFY_DIR_RE.fullmatch(resolved_base.name):
                if resolved_base.exists():
                    shutil.rmtree(resolved_base, ignore_errors=True)
                if resolved_base.exists():
                    errors.append(f"verify directory residue remains: {resolved_base}")

        return len(errors) == 0, errors

    async def cleanup_orphans(self) -> CleanupOrphansResponse:
        """Remove any leftover `aoc-cand-vfy_*` containers, `aoc_inst_vfy_*` schemas, and `verify-*` dirs."""
        if self._lock.locked():
            return CleanupOrphansResponse(ok=True, errors=["skipped: verification currently active"])

        removed_containers: list[str] = []
        dropped_schemas: list[str] = []
        removed_dirs: list[str] = []
        errors: list[str] = []

        # 1. Containers by label/name prefix (verify + non-active womb orphans)
        active_womb_rec = self._womb_records.get(self._active_womb_key) if self._active_womb_key else None
        active_womb_container = str((active_womb_rec or {}).get("container_name") or "")
        active_womb_schema = str((active_womb_rec or {}).get("db_schema") or "")
        active_womb_dir = str(Path((active_womb_rec or {}).get("base_dir") or "").name) if active_womb_rec else ""
        try:
            rc, out, _ = await self._maybe_await(
                self._docker_fn(["ps", "-a", "--filter", "label=aoc.role=candidate_verifier", "--format", "{{.Names}}"])
            )
            names = {ln.strip() for ln in out.splitlines() if ln.strip()} if rc == 0 else set()
            rc2, out2, _ = await self._maybe_await(
                self._docker_fn(["ps", "-a", "--filter", "name=aoc-cand-vfy_", "--format", "{{.Names}}"])
            )
            if rc2 == 0:
                names.update(ln.strip() for ln in out2.splitlines() if ln.strip())
            rc3, out3, _ = await self._maybe_await(
                self._docker_fn(["ps", "-a", "--filter", "name=aoc-womb-", "--format", "{{.Names}}"])
            )
            if rc3 == 0:
                names.update(ln.strip() for ln in out3.splitlines() if ln.strip())
            for cname in sorted(names):
                if cname and cname == active_womb_container:
                    continue
                if not (is_valid_verify_container(cname) or is_valid_womb_container(cname)):
                    continue
                rm_rc, _, rm_err = await self._maybe_await(self._docker_fn(["rm", "-f", cname]))
                if rm_rc == 0 or "no such container" in rm_err.lower():
                    removed_containers.append(cname)
                else:
                    errors.append(f"remove container {cname}: {rm_err.strip()}")
        except Exception as exc:
            errors.append(f"cleanup containers failed: {exc}")

        # 2. Schemas matching verify or womb pattern
        try:
            schemas = await self._maybe_await(self._schema_list_fn())
            for sname in schemas:
                if str(sname) == active_womb_schema:
                    continue
                if is_valid_verify_schema(str(sname)) or is_valid_womb_schema(str(sname)):
                    ok_drop = bool(await self._maybe_await(self._schema_drop_fn(str(sname))))
                    if ok_drop:
                        dropped_schemas.append(str(sname))
                    else:
                        errors.append(f"drop schema failed: {sname}")
        except Exception as exc:
            errors.append(f"cleanup schemas failed: {exc}")

        # 3. Leftover verify-* and womb-* directories under instances_root
        try:
            if self.instances_root.is_dir():
                for child in sorted(self.instances_root.iterdir()):
                    if child.name == active_womb_dir:
                        continue
                    if child.is_dir() and (_VERIFY_DIR_RE.fullmatch(child.name) or _WOMB_DIR_RE.fullmatch(child.name)):
                        wt = child / "repo"
                        if wt.exists():
                            await self._maybe_await(
                                self._git_fn(self.repo_root, ["worktree", "remove", "--force", str(wt)])
                            )
                        shutil.rmtree(child, ignore_errors=True)
                        if not child.exists():
                            removed_dirs.append(child.name)
                        else:
                            errors.append(f"failed to remove dir: {child}")
            await self._maybe_await(self._git_fn(self.repo_root, ["worktree", "prune"]))
        except Exception as exc:
            errors.append(f"cleanup dirs failed: {exc}")

        return CleanupOrphansResponse(
            ok=len(errors) == 0,
            containers_removed=removed_containers,
            schemas_dropped=dropped_schemas,
            dirs_removed=removed_dirs,
            errors=errors,
        )

    async def verify_candidate(self, req: VerifyCandidateRequest) -> VerifyCandidateResponse:
        """Deploy candidate commit in isolation, probe health/APIs/cycle(s), scan logs, and teardown."""
        async with self._lock:
            t0 = time.monotonic()
            self._total_verifications += 1
            hex8 = uuid.uuid4().hex[:8]
            verify_id = f"vfy_{hex8}"
            container_name = f"aoc-cand-{verify_id}"
            db_schema = f"aoc_inst_{verify_id}"
            base_dir = self.instances_root / f"verify-{hex8}"
            wt_dir = base_dir / "repo"
            ws_dir = base_dir / "workspace"

            checks: list[VerifyCheckItem] = []
            resolved_commit = ""
            api_port: int | None = None
            image_rebuild_needed = False
            startup_ok = False
            api_smoke_ok = False
            constitution_ok = False
            cycles_attempted = 0
            cycles_succeeded = 0
            cycle_outcomes: list[dict[str, Any]] = []
            drives_snapshot: list[dict[str, Any]] = []
            logs_clean = False
            log_error_lines: list[str] = []
            error_msg: str | None = None
            container_created = False
            worktree_created = False

            try:
                # 1. Disk safety gate
                free_ratio = float(self._disk_free_ratio_fn(self.instances_root))
                if free_ratio < self.min_free_disk_ratio:
                    checks.append(
                        VerifyCheckItem(
                            name="disk_headroom",
                            passed=False,
                            detail=f"free={free_ratio:.1%} < min={self.min_free_disk_ratio:.0%}",
                        )
                    )
                    error_msg = f"Insufficient disk headroom ({free_ratio:.1%} < {self.min_free_disk_ratio:.0%})"
                    return self._build_response(
                        passed=False,
                        verify_id=verify_id,
                        req=req,
                        resolved_commit=resolved_commit,
                        container_name=container_name,
                        db_schema=db_schema,
                        api_port=api_port,
                        image_rebuild_needed=image_rebuild_needed,
                        startup_ok=startup_ok,
                        api_smoke_ok=api_smoke_ok,
                        constitution_ok=constitution_ok,
                        cycles_attempted=cycles_attempted,
                        cycles_succeeded=cycles_succeeded,
                        cycle_outcomes=cycle_outcomes,
                        drives_snapshot=drives_snapshot,
                        logs_clean=logs_clean,
                        log_error_lines=log_error_lines,
                        zero_residual=True,
                        cleanup_errors=[],
                        duration_seconds=time.monotonic() - t0,
                        checks=checks,
                        error=error_msg,
                    )
                checks.append(VerifyCheckItem(name="disk_headroom", passed=True, detail=f"free={free_ratio:.1%}"))

                # 2. Resolve commit SHA
                rc, out, err = await self._maybe_await(
                    self._git_fn(self.repo_root, ["rev-parse", "--verify", f"{req.git_ref}^{{commit}}"])
                )
                if rc != 0 or not out.strip():
                    error_msg = f"Cannot resolve git_ref '{req.git_ref}': {(err or out).strip()}"
                    checks.append(VerifyCheckItem(name="resolve_git_ref", passed=False, detail=error_msg[:200]))
                    raise RuntimeError(error_msg)
                resolved_commit = out.strip()
                checks.append(
                    VerifyCheckItem(name="resolve_git_ref", passed=True, detail=resolved_commit[:12])
                )

                # 3. Inspect changed files vs main for hard-lock violations & image rebuild signal
                rc_diff, out_diff, _ = await self._maybe_await(
                    self._git_fn(self.repo_root, ["diff", "--name-only", f"main...{resolved_commit}"])
                )
                changed = [ln.strip() for ln in out_diff.splitlines() if ln.strip()] if rc_diff == 0 else []
                locked_hits = [p for p in changed if is_hard_locked_path(p)[0]]
                if locked_hits:
                    error_msg = f"Candidate modifies hard-locked paths: {locked_hits}"
                    checks.append(VerifyCheckItem(name="hard_lock_diff", passed=False, detail=error_msg[:200]))
                    raise PermissionError(error_msg)
                image_rebuild_needed = any(p in _REBUILD_TRIGGER_FILES for p in changed)
                checks.append(
                    VerifyCheckItem(
                        name="hard_lock_diff",
                        passed=True,
                        detail=f"changed={len(changed)}, rebuild_needed={image_rebuild_needed}",
                    )
                )

                # 4. Create detached worktree + isolated workspace
                base_dir.mkdir(parents=True, exist_ok=True)
                ws_dir.mkdir(parents=True, exist_ok=True)
                rc_wt, _, err_wt = await self._maybe_await(
                    self._git_fn(self.repo_root, ["worktree", "add", "--detach", str(wt_dir), resolved_commit])
                )
                if rc_wt != 0:
                    error_msg = f"git worktree add failed: {err_wt.strip()}"
                    checks.append(VerifyCheckItem(name="checkout_worktree", passed=False, detail=error_msg[:200]))
                    raise RuntimeError(error_msg)
                worktree_created = True

                missing_const = [f for f in CONSTITUTIONAL_FILES if not (wt_dir / f).is_file()]
                constitution_ok = len(missing_const) == 0
                checks.append(
                    VerifyCheckItem(
                        name="constitutional_files",
                        passed=constitution_ok,
                        detail=f"{len(CONSTITUTIONAL_FILES) - len(missing_const)}/{len(CONSTITUTIONAL_FILES)} present"
                        if constitution_ok
                        else f"missing={missing_const[:5]}",
                    )
                )
                if not constitution_ok:
                    error_msg = f"Missing constitutional files in candidate: {missing_const}"
                    raise RuntimeError(error_msg)

                staging_agents_yaml: Path | None = None
                src_agents = wt_dir / "config" / "agents.yaml"
                if src_agents.is_file():
                    staging_agents_yaml = _write_staging_agents_yaml(src_agents, base_dir / "agents.staging.yaml")

                # 5. Allocate local port and launch isolated candidate container
                api_port = int(self._port_allocator_fn(self.port_start, self.port_end))
                docker_args = self.build_docker_run_args(
                    hex8=hex8,
                    container_name=container_name,
                    db_schema=db_schema,
                    wt_dir=wt_dir,
                    ws_dir=ws_dir,
                    api_port=api_port,
                    staging_agents_yaml=staging_agents_yaml,
                )
                rc_run, _, err_run = await self._maybe_await(self._docker_fn(docker_args))
                if rc_run != 0:
                    error_msg = f"docker run failed: {err_run.strip()}"
                    checks.append(VerifyCheckItem(name="container_launch", passed=False, detail=error_msg[:200]))
                    raise RuntimeError(error_msg)
                container_created = True
                checks.append(
                    VerifyCheckItem(
                        name="container_launch",
                        passed=True,
                        detail=f"{container_name} @ 127.0.0.1:{api_port}",
                    )
                )

                # 6. Health polling
                base_url = f"http://127.0.0.1:{api_port}"
                health_budget = min(90.0, max(30.0, float(req.timeout_seconds) * 0.45))
                health_deadline = time.monotonic() + health_budget
                last_health_detail = "no response"
                async with self._make_http_client(timeout=10.0) as client:
                    while time.monotonic() < health_deadline:
                        try:
                            resp = await client.get(f"{base_url}/health")
                            if resp.status_code == 200:
                                body = resp.json()
                                last_health_detail = json.dumps(body, ensure_ascii=False)[:200]
                                if (
                                    body.get("status") == "ok"
                                    and body.get("database") == "ok"
                                    and body.get("lifecycle") == "ACTIVE"
                                    and body.get("scheduler_running") is False
                                ):
                                    startup_ok = True
                                    break
                        except Exception as exc:
                            last_health_detail = str(exc)[:180]
                        await asyncio.sleep(1.5)

                    checks.append(
                        VerifyCheckItem(name="health_probe", passed=startup_ok, detail=last_health_detail)
                    )
                    if not startup_ok:
                        error_msg = f"Candidate /health probe failed: {last_health_detail}"
                        raise RuntimeError(error_msg)

                    # 7. Authenticated API smoke checks
                    headers = {"Authorization": f"Bearer {self.admin_key}"} if self.admin_key else {}
                    r_drv = await client.get(f"{base_url}/drives", headers=headers)
                    r_cfg = await client.get(f"{base_url}/v2/control-center/config", headers=headers)
                    r_se = await client.get(f"{base_url}/v5/observability/self-evolution?hours=24", headers=headers)
                    cfg_domains = len((r_cfg.json() or {}).get("domains") or []) if r_cfg.status_code == 200 else 0
                    api_smoke_ok = (
                        r_drv.status_code == 200
                        and r_cfg.status_code == 200
                        and cfg_domains == 12
                        and r_se.status_code == 200
                    )
                    checks.append(
                        VerifyCheckItem(
                            name="api_smoke",
                            passed=api_smoke_ok,
                            detail=f"drives={r_drv.status_code}, cc_cfg={r_cfg.status_code}({cfg_domains}d), se={r_se.status_code}",
                        )
                    )
                    if not api_smoke_ok:
                        error_msg = f"API smoke failed: drives={r_drv.status_code}, cfg={r_cfg.status_code}, se={r_se.status_code}"
                        raise RuntimeError(error_msg)

                    # 8. Execute bounded live autonomous cycle(s)
                    if req.run_cycles > 0:
                        if req.seed_topic:
                            seed_topics = [
                                (
                                    f"verify:staging_smoke_{hex8}_1",
                                    "Candidate Staging Smoke: Structured LLM Output Reliability",
                                    "Safe read-only brain_research verification topic on structured JSON output validation and retry bounds.",
                                ),
                                (
                                    f"verify:staging_smoke_{hex8}_2",
                                    "Candidate Staging Smoke: Bounded Autonomous Agent Verification",
                                    "Safe read-only brain_research verification topic on isolated container staging checks.",
                                ),
                                (
                                    f"verify:staging_smoke_{hex8}_3",
                                    "Candidate Staging Smoke: Async PostgreSQL Schema Isolation",
                                    "Safe read-only brain_research verification topic on ephemeral schema isolation and cleanup.",
                                ),
                            ]
                            for s_key, s_title, s_summary in seed_topics:
                                await client.post(
                                    f"{base_url}/world",
                                    headers=headers,
                                    json={
                                        "kind": "knowledge_topic",
                                        "key": s_key,
                                        "value": {
                                            "title": s_title,
                                            "summary": s_summary,
                                            "domain": "systems",
                                        },
                                        "status": "open",
                                        "source": "candidate_verifier",
                                        "is_simulated": False,
                                        "wake": False,
                                    },
                                )

                        for idx in range(req.run_cycles):
                            remaining = max(15.0, float(req.timeout_seconds) - (time.monotonic() - t0) - 10.0)
                            cycles_attempted += 1
                            c_resp = await client.post(
                                f"{base_url}/control/cycle",
                                headers=headers,
                                timeout=remaining,
                            )
                            if c_resp.status_code >= 400:
                                cycle_outcomes.append(
                                    {"cycle_idx": idx + 1, "status_code": c_resp.status_code, "error": c_resp.text[:240]}
                                )
                                break
                            c_data = c_resp.json()
                            outcome = str(c_data.get("outcome") or "UNKNOWN").upper()
                            dec = c_data.get("decision") if isinstance(c_data.get("decision"), dict) else {}
                            entry: dict[str, Any] = {
                                "cycle_idx": idx + 1,
                                "outcome": outcome,
                                "selected_drive": dec.get("selected_drive"),
                                "seconds": c_data.get("seconds"),
                            }
                            exec_sum = (
                                c_data.get("execution_summary")
                                if isinstance(c_data.get("execution_summary"), dict)
                                else {}
                            )
                            if exec_sum.get("assigned_agent"):
                                entry["assigned_agent"] = exec_sum.get("assigned_agent")
                            sc = c_data.get("state_changes") if isinstance(c_data.get("state_changes"), dict) else {}
                            err_note = c_data.get("error") or sc.get("error")
                            if err_note:
                                entry["error"] = str(err_note)[:200]
                            cycle_outcomes.append(entry)
                            if outcome in _HEALTHY_CYCLE_OUTCOMES:
                                cycles_succeeded += 1

                        r_drv_after = await client.get(f"{base_url}/drives", headers=headers)
                        if r_drv_after.status_code == 200 and isinstance(r_drv_after.json(), list):
                            drives_snapshot = [
                                {
                                    "drive_type": d.get("drive_type"),
                                    "satisfaction": round(float(d.get("satisfaction") or 0.0), 4),
                                    "urgency": round(float(d.get("urgency") or 0.0), 4),
                                    "notes": list(d.get("notes") or [])[:4],
                                }
                                for d in r_drv_after.json()
                                if isinstance(d, dict)
                            ]

                    cycles_ok = cycles_succeeded == req.run_cycles
                    checks.append(
                        VerifyCheckItem(
                            name="live_cycles",
                            passed=cycles_ok,
                            detail=f"{cycles_succeeded}/{req.run_cycles} healthy ({[c.get('outcome') for c in cycle_outcomes]})",
                        )
                    )
                    if not cycles_ok:
                        error_msg = f"Live cycles check failed ({cycles_succeeded}/{req.run_cycles}): {cycle_outcomes}"

            except Exception as exc:
                exc_desc = f"{type(exc).__name__}: {exc}".strip().rstrip(":").strip()
                if not error_msg:
                    error_msg = exc_desc or type(exc).__name__
            finally:
                if container_created:
                    try:
                        rc_logs, out_logs, err_logs = await self._maybe_await(
                            self._docker_fn(["logs", "--tail", "400", container_name])
                        )
                        combined_logs = (out_logs or "") + ("\n" + err_logs if err_logs else "")
                        if rc_logs != 0:
                            logs_clean = False
                            log_error_lines = [f"docker logs failed (rc={rc_logs})"]
                        else:
                            logs_clean, log_error_lines = _scan_logs_for_errors(combined_logs)
                        tail_lines = [ln.strip() for ln in combined_logs.splitlines() if ln.strip()][-3:]
                        detail = "clean (0 tracebacks)" if logs_clean else f"errors={log_error_lines[:2]}"
                        if error_msg and tail_lines:
                            detail = f"{detail} | tail={' | '.join(tail_lines)[:260]}"
                        checks.append(
                            VerifyCheckItem(
                                name="container_logs",
                                passed=logs_clean,
                                detail=detail[:360],
                            )
                        )
                        if not logs_clean and not error_msg:
                            error_msg = f"Container logs contain errors: {log_error_lines[:2]}"
                    except Exception as log_exc:
                        logs_clean = False
                        log_error_lines = [f"{type(log_exc).__name__}: {log_exc}"[:200]]
                        checks.append(
                            VerifyCheckItem(
                                name="container_logs",
                                passed=False,
                                detail=log_error_lines[0],
                            )
                        )

                zero_residual, cleanup_errors = await self._teardown_candidate(
                    container_name=container_name if container_created else "",
                    db_schema=db_schema,
                    wt_dir=wt_dir if worktree_created else None,
                    base_dir=base_dir,
                )
                checks.append(
                    VerifyCheckItem(
                        name="zero_residual_cleanup",
                        passed=zero_residual,
                        detail="clean" if zero_residual else "; ".join(cleanup_errors)[:200],
                    )
                )

            all_ok = (
                startup_ok
                and api_smoke_ok
                and constitution_ok
                and cycles_succeeded == req.run_cycles
                and logs_clean
                and zero_residual
                and error_msg is None
            )
            return self._build_response(
                passed=all_ok,
                verify_id=verify_id,
                req=req,
                resolved_commit=resolved_commit,
                container_name=container_name,
                db_schema=db_schema,
                api_port=api_port,
                image_rebuild_needed=image_rebuild_needed,
                startup_ok=startup_ok,
                api_smoke_ok=api_smoke_ok,
                constitution_ok=constitution_ok,
                cycles_attempted=cycles_attempted,
                cycles_succeeded=cycles_succeeded,
                cycle_outcomes=cycle_outcomes,
                drives_snapshot=drives_snapshot,
                logs_clean=logs_clean,
                log_error_lines=log_error_lines,
                zero_residual=zero_residual,
                cleanup_errors=cleanup_errors,
                duration_seconds=time.monotonic() - t0,
                checks=checks,
                error=error_msg,
            )

    @staticmethod
    def _build_response(
        *,
        passed: bool,
        verify_id: str,
        req: VerifyCandidateRequest,
        resolved_commit: str,
        container_name: str,
        db_schema: str,
        api_port: int | None,
        image_rebuild_needed: bool,
        startup_ok: bool,
        api_smoke_ok: bool,
        constitution_ok: bool,
        cycles_attempted: int,
        cycles_succeeded: int,
        cycle_outcomes: list[dict[str, Any]],
        drives_snapshot: list[dict[str, Any]],
        logs_clean: bool,
        log_error_lines: list[str],
        zero_residual: bool,
        cleanup_errors: list[str],
        duration_seconds: float,
        checks: list[VerifyCheckItem],
        error: str | None,
    ) -> VerifyCandidateResponse:
        status_zh = "✅ 隔离部署实盘验证通过" if passed else "❌ 隔离部署实盘验证失败"
        summary = (
            f"{status_zh} | ref={req.git_ref} ({resolved_commit[:12] or 'unresolved'}) | "
            f"探活={'OK' if startup_ok else 'FAIL'} | API={'OK' if api_smoke_ok else 'FAIL'} | "
            f"实盘周期={cycles_succeeded}/{req.run_cycles} | 日志={'0异常' if logs_clean else '有异常'} | "
            f"零残留={'是' if zero_residual else '否'} | 耗时={duration_seconds:.1f}s"
        )
        return VerifyCandidateResponse(
            ok=True,
            passed=passed,
            verify_id=verify_id,
            proposal_key=req.proposal_key,
            git_ref=req.git_ref,
            resolved_commit=resolved_commit,
            container_name=container_name,
            db_schema=db_schema,
            api_port=api_port,
            image_rebuild_needed=image_rebuild_needed,
            startup_ok=startup_ok,
            api_smoke_ok=api_smoke_ok,
            constitution_ok=constitution_ok,
            cycles_attempted=cycles_attempted,
            cycles_succeeded=cycles_succeeded,
            cycle_outcomes=cycle_outcomes,
            drives_snapshot=drives_snapshot,
            logs_clean=logs_clean,
            log_error_lines=log_error_lines,
            zero_residual=zero_residual,
            cleanup_errors=cleanup_errors,
            duration_seconds=round(duration_seconds, 2),
            checks=checks,
            summary=summary,
            error=error,
        )

    # ═══════════════════════════════════════════════════════════════════════════
    # V6.1 Blank-Slate Womb Incubator, Promotion Watchdog & Rollback Engine
    # ═══════════════════════════════════════════════════════════════════════════
    def _save_womb_state(self) -> None:
        try:
            self._womb_state_path.parent.mkdir(parents=True, exist_ok=True)
            compact = {
                k: {
                    fk: fv
                    for fk, fv in v.items()
                    if fk
                    in {
                        "embryo_key",
                        "proposal_key",
                        "source_idea_key",
                        "stage",
                        "parent_commit",
                        "resolved_commit",
                        "container_name",
                        "db_schema",
                        "api_port",
                        "rollback_tag",
                        "rollback_image_tag",
                        "failure_reason",
                        "updated_at",
                    }
                }
                for k, v in list(self._womb_records.items())[-20:]
            }
            payload = {"active_womb_key": self._active_womb_key, "records": compact}
            self._womb_state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning("womb.state_save_failed", error=str(exc))

    def _parse_chat_ids(self) -> list[str]:
        raw = str(self._telegram_chat_id or "").strip()
        if not raw:
            return []
        if raw.startswith("["):
            try:
                loaded = json.loads(raw)
                return [str(x).strip() for x in loaded if str(x).strip()]
            except Exception:
                pass
        return [p.strip().strip('"').strip("'") for p in raw.split(",") if p.strip()]

    async def _send_telegram_alert(self, text_msg: str) -> None:
        token = str(self._telegram_bot_token or "").strip()
        chats = self._parse_chat_ids()
        if not token or not chats:
            return
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            async with self._make_http_client(timeout=10.0) as client:
                for cid in chats[:2]:
                    await client.post(url, json={"chat_id": cid, "text": text_msg[:3800]})
        except Exception as exc:
            logger.warning("womb.telegram_alert_failed", error=str(exc))

    async def _host_pg_scalar(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        db = Database(self.pg_host_db_url)
        try:
            async with db.engine.connect() as conn:
                return (await conn.execute(text(sql), params or {})).scalar_one_or_none()
        except Exception:
            return None
        finally:
            await db.dispose()

    async def _host_pg_exec(self, sql: str, params: dict[str, Any] | None = None) -> None:
        db = Database(self.pg_host_db_url)
        try:
            async with db.engine.begin() as conn:
                await conn.execute(text(sql), params or {})
        except Exception as exc:
            logger.warning("womb.host_pg_exec_failed", error=str(exc))
        finally:
            await db.dispose()

    async def _db_is_t_minus_1_halted(self) -> bool:
        hit = await self._host_pg_scalar(
            "SELECT 1 FROM public.world_states WHERE kind = 'emergency_halt' AND status = 'active' LIMIT 1"
        )
        return hit is not None

    async def _db_has_running_tasks(self) -> bool:
        cnt = await self._host_pg_scalar(
            "SELECT count(*) FROM public.agent_tasks WHERE status = 'RUNNING'"
        )
        return int(cnt or 0) > 0

    async def _db_update_womb(
        self,
        embryo_key: str,
        *,
        stage: str | None = None,
        rollback_tag: str | None = None,
        rollback_image_tag: str | None = None,
        watchdog_report: dict[str, Any] | None = None,
        failure_reason: str | None = None,
        finished: bool = False,
    ) -> None:
        sets: list[str] = ["updated_at = NOW()"]
        params: dict[str, Any] = {"ek": embryo_key}
        if stage is not None:
            sets.append("stage = :stage")
            params["stage"] = stage
        if rollback_tag is not None:
            sets.append("rollback_tag = :rtag")
            params["rtag"] = rollback_tag
        if rollback_image_tag is not None:
            sets.append("rollback_image_tag = :rimg")
            params["rimg"] = rollback_image_tag
        if watchdog_report is not None:
            sets.append("watchdog_report = CAST(:wrep AS JSONB)")
            params["wrep"] = json.dumps(watchdog_report, ensure_ascii=False)
        if failure_reason is not None:
            sets.append("failure_reason = :freason")
            params["freason"] = failure_reason[:1000]
        if finished:
            sets.append("finished_at = NOW()")
        sql = f"UPDATE public.womb_incubations SET {', '.join(sets)} WHERE embryo_key = :ek"
        await self._host_pg_exec(sql, params)

    async def _db_mark_source_idea(self, idea_key: str | None, *, status: str) -> None:
        if not idea_key:
            return
        await self._host_pg_exec(
            "UPDATE public.world_states SET status = :st, updated_at = NOW() "
            "WHERE kind = 'idea_pool' AND key = :k",
            {"st": status, "k": idea_key},
        )

    async def _db_set_rollback_cooldown(self, hours: float = 2.0, reason: str = "") -> None:
        until_iso = (utcnow() + __import__("datetime").timedelta(hours=hours)).isoformat()
        val = json.dumps({"cooldown_until": until_iso, "reason": reason[:300]}, ensure_ascii=False)
        await self._host_pg_exec(
            "INSERT INTO public.world_states (id, kind, key, value, status, source, is_simulated, updated_at, created_at) "
            "VALUES (:id, 'womb_state', 'rollback_cooldown', CAST(:val AS JSONB), 'active', 'womb_watchdog', false, NOW(), NOW()) "
            "ON CONFLICT (kind, key) DO UPDATE SET value = CAST(:val AS JSONB), status = 'active', updated_at = NOW()",
            {"id": str(uuid.uuid4()), "val": val},
        )

    async def _db_record_birth_lineage(
        self,
        *,
        embryo_key: str,
        generation: int,
        embryo_commit: str,
        rollback_tag: str,
        fitness_comparison: dict[str, Any],
    ) -> None:
        inst_id = str(uuid.uuid4())
        parent_id = await self._host_pg_scalar(
            "SELECT id FROM public.instance_registry WHERE role = 'PRIMARY' AND status = 'ACTIVE' ORDER BY generation DESC LIMIT 1"
        )
        await self._host_pg_exec(
            "UPDATE public.instance_registry SET role = 'RETIRED_ARCHIVE', status = 'RETIRED', "
            "retired_at = NOW(), updated_at = NOW() WHERE role = 'PRIMARY' AND status = 'ACTIVE'"
        )
        await self._host_pg_exec(
            "INSERT INTO public.instance_registry "
            "(id, instance_key, generation, parent_instance_id, role, status, db_schema, letta_agent_name, "
            "git_branch, git_commit, workspace_root, api_port, blank_slate_verified, resource_snapshot, created_at, updated_at) "
            "VALUES (:id, :ek, :gen, :pid, 'PRIMARY', 'ACTIVE', 'public', 'aoc-primary', 'main', :sha, '/home/ubuntu/aoc-workspaces', "
            "9200, true, CAST(:snap AS JSONB), NOW(), NOW()) "
            "ON CONFLICT (instance_key) DO UPDATE SET status = 'ACTIVE', role = 'PRIMARY', git_commit = :sha, updated_at = NOW()",
            {
                "id": inst_id,
                "ek": embryo_key,
                "gen": generation,
                "pid": str(parent_id) if parent_id else None,
                "sha": embryo_commit,
                "snap": json.dumps({"rollback_tag": rollback_tag, "fitness_comparison": fitness_comparison}, ensure_ascii=False),
            },
        )

    def build_womb_docker_run_args(
        self,
        *,
        hex8: str,
        embryo_key: str,
        container_name: str,
        db_schema: str,
        wt_dir: Path,
        ws_dir: Path,
        api_port: int,
        staging_agents_yaml: Path | None = None,
    ) -> list[str]:
        """Construct strictly blank-slate `docker run` arguments for an isolated womb incubator."""
        if not is_valid_womb_container(container_name):
            raise ValueError(f"Invalid womb container_name: {container_name}")
        if not is_valid_womb_schema(db_schema):
            raise ValueError(f"Invalid womb db_schema: {db_schema}")

        args: list[str] = [
            "run",
            "-d",
            "--name",
            container_name,
            "--label",
            "aoc.role=womb_incubator",
            "--label",
            f"aoc.embryo_key={embryo_key}",
            "--network",
            self.docker_network,
            "--memory",
            "1024m",
            "--cpus",
            "1.5",
            "-p",
            f"127.0.0.1:{api_port}:9200",
        ]
        env_file = self.repo_root / ".env"
        if env_file.is_file():
            args.extend(["--env-file", str(env_file)])

        args.extend(
            [
                "-v",
                f"{wt_dir / 'app'}:/app/app:ro",
                "-v",
                f"{wt_dir / 'config'}:/app/config:ro",
            ]
        )
        if staging_agents_yaml is not None:
            args.extend(["-v", f"{staging_agents_yaml}:/app/config/agents.yaml:ro"])
        if (wt_dir / "tests").is_dir():
            args.extend(["-v", f"{wt_dir / 'tests'}:/app/tests:ro"])
        args.extend(
            [
                "-v",
                f"{wt_dir / 'migrations'}:/app/migrations:ro",
                "-v",
                f"{wt_dir / 'main.py'}:/app/main.py:ro",
                "-v",
                f"{ws_dir}:{ws_dir}",
            ]
        )
        emb_cache = self.repo_root / ".cache" / "embeddings"
        if emb_cache.exists():
            args.extend(["-v", f"{emb_cache}:/app/.cache/embeddings:ro"])

        isolated_envs = {
            "AOC_ORGANISM__NAME": f"AOC-{embryo_key}",
            "AOC_DATABASE__URL": self._container_db_url(),
            "AOC_DATABASE__SCHEMA_NAME": db_schema,
            "AOC_API__HOST": "0.0.0.0",
            "AOC_ENABLE_SCHEDULER": "false",
            "AOC_RUNNER__ENABLED": "false",
            "AOC_MEMORY__PROVIDER": "none",
            "AOC_MEMORY__EMBEDDING_ENDPOINT": "http://127.0.0.1:9200/v1",
            "AOC_EMBEDDING__PROVIDER": "local_onnx",
            "AOC_TELEGRAM__ENABLED": "false",
            "AOC_TELEGRAM__POLLING_ENABLED": "false",
            "AOC_SOCIAL__ENABLED": "false",
            "AOC_VERIFIER__ENABLED": "false",
            "AOC_KERNEL_V3__SELF_EDIT_ENABLED": "false",
            "AOC_KERNEL_V3__SELF_EDIT_DEPLOY_VERIFY_ENABLED": "false",
            "AOC_KERNEL_V3__V61_WOMB_ENABLED": "false",
            "AOC_KERNEL_V3__V61_WOMB_AUTO_PROMOTE_ENABLED": "false",
            "AOC_KERNEL_V3__V61_BIRTH_INHERITANCE_ENABLED": "false",
            "AOC_KERNEL_V3__V6_PRIORITY_ARBITER_ENABLED": "true",
            "AOC_KERNEL_V3__V6_STRATEGIC_GOALS_ENABLED": "true",
            "AOC_KERNEL_V3__V6_IDEA_FIRST_ENFORCED": "true",
            "AOC_RUNTIME__MAX_WAIT_PER_CYCLE_SECONDS": "60",
            "AOC_KERNEL_V3__MAX_BRAIN_RESEARCH_MCP_CALLS": "2",
            "AOC_KERNEL_V3__WORLD_POLL_ON_PERCEIVE": "false",
            "AOC_KERNEL_V3__SEARXNG_URL": "http://aoc-searxng:8080",
            "AOC_KERNEL_V3__AFFECT_ENABLED": "true",
            "AOC_KERNEL_V3__SKILL_RUNTIME_ENABLED": "true",
            "AOC_KERNEL_V3__SKILL_FIRST_PLANNING_ENABLED": "true",
            "AOC_KERNEL_V3__SKILL_MCP_BRIDGE_ENABLED": "true",
            "AOC_KERNEL_V3__PLAYBOOKS_ENABLED": "true",
            "AOC_KERNEL_V3__OPEN_PUBLIC_PERCEPTION_ENABLED": "true",
            "AOC_KERNEL_V3__INVESTIGATIONS_ENABLED": "true",
            "AOC_KERNEL_V3__BRAIN_RESEARCH_ENABLED": "true",
            "AOC_KERNEL_V3__INTEREST_PORTFOLIO_ENABLED": "true",
            "AOC_KERNEL_V3__REPRODUCTION_QUALITY_SCORING_ENABLED": "true",
            "AOC_GOVERNANCE__WORKSPACE_ROOT": str(ws_dir),
        }
        for k, v in isolated_envs.items():
            args.extend(["-e", f"{k}={v}"])
        args.append(self.docker_image)
        return args

    async def _teardown_womb(
        self,
        *,
        container_name: str,
        db_schema: str,
        wt_dir: Path | None,
        base_dir: Path | None,
    ) -> tuple[bool, list[str]]:
        errors: list[str] = []
        if container_name and is_valid_womb_container(container_name):
            try:
                rc, _, err = await self._maybe_await(self._docker_fn(["rm", "-f", container_name]))
                if rc != 0 and "no such container" not in err.lower():
                    errors.append(f"docker rm -f failed: {err.strip() or rc}")
            except Exception as exc:
                errors.append(f"docker rm -f error: {exc}")

        if db_schema and is_valid_womb_schema(db_schema):
            try:
                dropped = bool(await self._maybe_await(self._schema_drop_fn(db_schema)))
                if not dropped:
                    errors.append(f"schema drop returned False: {db_schema}")
                elif bool(await self._maybe_await(self._schema_exists_fn(db_schema))):
                    errors.append(f"residual schema remains: {db_schema}")
            except Exception as exc:
                errors.append(f"schema drop error: {exc}")

        if wt_dir is not None and wt_dir.exists():
            try:
                await self._maybe_await(self._git_fn(self.repo_root, ["worktree", "remove", "--force", str(wt_dir)]))
            except Exception as exc:
                errors.append(f"git worktree remove error: {exc}")
        try:
            await self._maybe_await(self._git_fn(self.repo_root, ["worktree", "prune"]))
        except Exception:
            pass

        if base_dir is not None:
            resolved_base = base_dir.resolve()
            if self.instances_root in resolved_base.parents and _WOMB_DIR_RE.fullmatch(resolved_base.name):
                if resolved_base.exists():
                    shutil.rmtree(resolved_base, ignore_errors=True)
                if resolved_base.exists():
                    errors.append(f"womb dir residue remains: {resolved_base}")

        return len(errors) == 0, errors

    async def womb_start(self, req: WombStartRequest) -> WombStartResponse:
        """Start an isolated, zero-inheritance blank-slate womb incubator container."""
        async with self._womb_lock:
            if self._active_womb_key is not None and self._active_womb_key != req.embryo_key:
                prev = self._womb_records.get(self._active_womb_key) or {}
                if prev.get("stage") in {"FERTILIZED", "INCUBATING", "EVALUATING", "BIRTHING", "WATCHDOG"}:
                    return WombStartResponse(
                        passed=False,
                        embryo_key=req.embryo_key,
                        stage="CULLED",
                        error=f"Single-embryo womb busy with active embryo '{self._active_womb_key}'",
                    )
                self._active_womb_key = None

            free_ratio = float(self._disk_free_ratio_fn(self.instances_root))
            if free_ratio < self.min_free_disk_ratio:
                return WombStartResponse(
                    passed=False,
                    embryo_key=req.embryo_key,
                    stage="CULLED",
                    error=f"Insufficient disk headroom ({free_ratio:.1%} < {self.min_free_disk_ratio:.0%})",
                )

            rc_main, out_main, err_main = await self._maybe_await(
                self._git_fn(self.repo_root, ["rev-parse", "--verify", "main^{commit}"])
            )
            parent_commit = out_main.strip() if rc_main == 0 else ""

            rc_sha, out_sha, err_sha = await self._maybe_await(
                self._git_fn(self.repo_root, ["rev-parse", "--verify", f"{req.git_ref}^{{commit}}"])
            )
            if rc_sha != 0 or not out_sha.strip():
                return WombStartResponse(
                    passed=False,
                    embryo_key=req.embryo_key,
                    parent_commit=parent_commit,
                    stage="CULLED",
                    error=f"Cannot resolve git_ref '{req.git_ref}': {(err_sha or out_sha).strip()}",
                )
            resolved_commit = out_sha.strip()

            changed_files: list[str] = []
            hard_lock_violations: list[str] = []
            if req.is_baseline:
                if parent_commit and resolved_commit != parent_commit and req.git_ref != "main":
                    return WombStartResponse(
                        passed=False,
                        embryo_key=req.embryo_key,
                        parent_commit=parent_commit,
                        resolved_commit=resolved_commit,
                        stage="CULLED",
                        error="Baseline womb must target main commit",
                    )
            else:
                rc_diff, out_diff, _ = await self._maybe_await(
                    self._git_fn(self.repo_root, ["diff", "--name-only", f"main...{resolved_commit}"])
                )
                changed_files = [ln.strip() for ln in out_diff.splitlines() if ln.strip()] if rc_diff == 0 else []
                for p in changed_files:
                    locked, reason = is_womb_hard_locked(p)
                    if locked:
                        hard_lock_violations.append(f"{p} ({reason})")
                if hard_lock_violations:
                    return WombStartResponse(
                        passed=False,
                        embryo_key=req.embryo_key,
                        parent_commit=parent_commit,
                        resolved_commit=resolved_commit,
                        stage="CULLED",
                        hard_lock_passed=False,
                        hard_lock_violations=hard_lock_violations,
                        error=f"REJECTED_CONSTITUTIONAL: {hard_lock_violations[:4]}",
                    )

            hex8 = uuid.uuid4().hex[:8]
            container_name = f"aoc-womb-{hex8}"
            db_schema = f"aoc_womb_{hex8}"
            base_dir = self.instances_root / f"womb-{hex8}"
            wt_dir = base_dir / "repo"
            ws_dir = base_dir / "workspace"
            worktree_created = False
            container_created = False
            api_port: int | None = None
            blank_slate_dict: dict[str, Any] = {}

            try:
                base_dir.mkdir(parents=True, exist_ok=True)
                ws_dir.mkdir(parents=True, exist_ok=True)
                rc_wt, _, err_wt = await self._maybe_await(
                    self._git_fn(self.repo_root, ["worktree", "add", "--detach", str(wt_dir), resolved_commit])
                )
                if rc_wt != 0:
                    raise RuntimeError(f"git worktree add failed: {err_wt.strip()}")
                worktree_created = True

                missing_immutable = [
                    f for f in CONSTITUTIONAL_FILES if not (wt_dir / f).is_file()
                ]
                if missing_immutable:
                    raise RuntimeError(f"Missing immutable constitutional files: {missing_immutable[:5]}")

                staging_agents_yaml: Path | None = None
                src_agents = wt_dir / "config" / "agents.yaml"
                if src_agents.is_file():
                    staging_agents_yaml = _write_staging_agents_yaml(src_agents, base_dir / "agents.staging.yaml")

                api_port = int(self._port_allocator_fn(self.port_start, self.port_end))
                docker_args = self.build_womb_docker_run_args(
                    hex8=hex8,
                    embryo_key=req.embryo_key,
                    container_name=container_name,
                    db_schema=db_schema,
                    wt_dir=wt_dir,
                    ws_dir=ws_dir,
                    api_port=api_port,
                    staging_agents_yaml=staging_agents_yaml,
                )
                rc_run, _, err_run = await self._maybe_await(self._docker_fn(docker_args))
                if rc_run != 0:
                    raise RuntimeError(f"womb docker run failed: {err_run.strip()}")
                container_created = True

                base_url = f"http://127.0.0.1:{api_port}"
                health_deadline = time.monotonic() + min(90.0, max(30.0, float(req.timeout_seconds) * 0.5))
                startup_ok = False
                last_detail = "no response"
                async with self._make_http_client(timeout=10.0) as client:
                    while time.monotonic() < health_deadline:
                        try:
                            resp = await client.get(f"{base_url}/health")
                            if resp.status_code == 200:
                                body = resp.json()
                                last_detail = json.dumps(body, ensure_ascii=False)[:200]
                                if (
                                    body.get("status") == "ok"
                                    and body.get("database") == "ok"
                                    and body.get("scheduler_running") is False
                                ):
                                    startup_ok = True
                                    break
                        except Exception as exc:
                            last_detail = str(exc)[:180]
                        await self._sleep_fn(1.5)
                if not startup_ok:
                    logs_hint = ""
                    try:
                        rc_lg, out_lg, err_lg = await self._maybe_await(
                            self._docker_fn(["logs", "--tail", "25", container_name])
                        )
                        combined = ((out_lg or "") + "\n" + (err_lg or "")).strip()
                        if rc_lg == 0 and combined:
                            logs_hint = f" | logs_tail={combined[-400:]}"
                    except Exception:
                        logs_hint = ""
                    raise RuntimeError(f"Womb /health probe failed: {last_detail}{logs_hint}")

                if self._blank_slate_verify_fn is not None:
                    bs_rep = await self._maybe_await(
                        self._blank_slate_verify_fn(req.embryo_key, db_schema)
                    )
                else:
                    bs_db = Database(self.pg_host_db_url, schema_name=db_schema)
                    try:
                        bs_rep = await verify_extended_blank_slate(
                            bs_db,
                            instance_key=req.embryo_key,
                            expected_schema=db_schema,
                        )
                    finally:
                        await bs_db.dispose()

                blank_slate_dict = (
                    bs_rep.model_dump(mode="json") if hasattr(bs_rep, "model_dump") else dict(bs_rep or {})
                )
                bs_passed = bool(blank_slate_dict.get("passed", False))
                if not bs_passed:
                    failed_checks = [c.get("name") for c in (blank_slate_dict.get("checks") or []) if not c.get("passed")]
                    raise RuntimeError(f"BlankSlateVerifier failed: {failed_checks}")

                self._active_womb_key = req.embryo_key
                self._womb_records[req.embryo_key] = {
                    "embryo_key": req.embryo_key,
                    "proposal_key": req.proposal_key,
                    "source_idea_key": req.source_idea_key,
                    "generation": req.generation,
                    "is_baseline": req.is_baseline,
                    "stage": "INCUBATING",
                    "parent_commit": parent_commit,
                    "resolved_commit": resolved_commit,
                    "changed_files": changed_files,
                    "container_name": container_name,
                    "db_schema": db_schema,
                    "api_port": api_port,
                    "base_dir": str(base_dir),
                    "wt_dir": str(wt_dir),
                    "ws_dir": str(ws_dir),
                    "hard_lock_passed": True,
                    "blank_slate_passed": True,
                    "blank_slate_report": blank_slate_dict,
                    "updated_at": utcnow().isoformat(),
                }
                self._save_womb_state()
                return WombStartResponse(
                    passed=True,
                    embryo_key=req.embryo_key,
                    stage="INCUBATING",
                    parent_commit=parent_commit,
                    resolved_commit=resolved_commit,
                    container_name=container_name,
                    db_schema=db_schema,
                    api_port=api_port,
                    worktree_path=str(wt_dir),
                    workspace_path=str(ws_dir),
                    hard_lock_passed=True,
                    blank_slate_passed=True,
                    blank_slate_report=blank_slate_dict,
                    zero_residual=False,
                )
            except Exception as exc:
                zero_res, cleanup_errs = await self._teardown_womb(
                    container_name=container_name if container_created else "",
                    db_schema=db_schema,
                    wt_dir=wt_dir if worktree_created else None,
                    base_dir=base_dir,
                )
                return WombStartResponse(
                    passed=False,
                    embryo_key=req.embryo_key,
                    stage="CULLED",
                    parent_commit=parent_commit,
                    resolved_commit=resolved_commit,
                    container_name=container_name,
                    db_schema=db_schema,
                    api_port=api_port,
                    hard_lock_passed=True,
                    blank_slate_passed=bool(blank_slate_dict.get("passed", False)),
                    blank_slate_report=blank_slate_dict,
                    zero_residual=zero_res,
                    error=f"{exc}" + (f" | cleanup_errors={cleanup_errs}" if cleanup_errs else ""),
                )

    async def womb_status(self, embryo_key: str) -> WombStatusResponse:
        rec = self._womb_records.get(embryo_key)
        if rec is None:
            return WombStatusResponse(found=False, embryo_key=embryo_key, stage="UNKNOWN")

        cname = str(rec.get("container_name") or "")
        running = False
        rss_mb: float | None = None
        logs_tail: list[str] = []
        if cname and is_valid_womb_container(cname):
            try:
                rc, out, _ = await self._maybe_await(
                    self._docker_fn(["inspect", "--format", "{{.State.Running}}", cname])
                )
                running = rc == 0 and out.strip().lower() == "true"
                if running:
                    rc_l, out_l, _ = await self._maybe_await(self._docker_fn(["logs", "--tail", "40", cname]))
                    if rc_l == 0:
                        logs_tail = [ln for ln in out_l.splitlines() if ln.strip()][-20:]
                    rc_s, out_s, _ = await self._maybe_await(
                        self._docker_fn(["stats", "--no-stream", "--format", "{{.MemUsage}}", cname])
                    )
                    if rc_s == 0 and out_s.strip():
                        from app.evolution.womb_evaluator import _parse_docker_mem_mb

                        rss_mb = _parse_docker_mem_mb(out_s.strip())
            except Exception:
                pass
        wt_task = self._watchdog_tasks.get(embryo_key)
        return WombStatusResponse(
            found=True,
            embryo_key=embryo_key,
            stage=str(rec.get("stage") or ""),
            container_name=cname,
            container_running=running,
            rss_mb=rss_mb,
            api_port=rec.get("api_port"),
            db_schema=str(rec.get("db_schema") or ""),
            logs_tail=logs_tail,
            watchdog_active=bool(wt_task is not None and not wt_task.done()),
            watchdog_report=dict(rec.get("watchdog_report") or {}),
            failure_reason=rec.get("failure_reason"),
        )

    async def womb_abort(self, embryo_key: str) -> WombAbortResponse:
        rec = self._womb_records.get(embryo_key)
        if rec is None:
            if self._active_womb_key == embryo_key:
                self._active_womb_key = None
            return WombAbortResponse(ok=True, embryo_key=embryo_key, stage="ABORTED", zero_residual=True)

        wt_task = self._watchdog_tasks.get(embryo_key)
        if wt_task is not None and not wt_task.done():
            wt_task.cancel()

        zero_res, cleanup_errs = await self._teardown_womb(
            container_name=str(rec.get("container_name") or ""),
            db_schema=str(rec.get("db_schema") or ""),
            wt_dir=Path(rec["wt_dir"]) if rec.get("wt_dir") else None,
            base_dir=Path(rec["base_dir"]) if rec.get("base_dir") else None,
        )
        rec["stage"] = "ABORTED"
        rec["updated_at"] = utcnow().isoformat()
        if self._active_womb_key == embryo_key:
            self._active_womb_key = None
        self._save_womb_state()
        return WombAbortResponse(
            ok=zero_res,
            embryo_key=embryo_key,
            stage="ABORTED",
            zero_residual=zero_res,
            cleanup_errors=cleanup_errs,
        )

    async def womb_run_trial(self, embryo_key: str, req: WombRunTrialRequest) -> WombTrialResponse:
        """Execute 3-track salted trial in the running womb container and compute deterministic fitness."""
        async with self._womb_lock:
            rec = self._womb_records.get(embryo_key)
            if rec is None:
                return WombTrialResponse(
                    passed=False,
                    embryo_key=embryo_key,
                    stage="CULLED",
                    error=f"Embryo '{embryo_key}' is not active in womb",
                )

            rec["stage"] = "EVALUATING"
            rec["updated_at"] = utcnow().isoformat()
            base_url = f"http://127.0.0.1:{rec['api_port']}"
            trial_report: dict[str, Any] = {}
            fitness: dict[str, Any] = {}
            comparison: dict[str, Any] = {}
            error_msg: str | None = None
            promo_ok = False
            zero_res = False

            try:
                async with self._make_http_client(timeout=float(req.timeout_seconds)) as client:
                    trial_report = await run_womb_salted_trial(
                        base_url=base_url,
                        container_name=str(rec["container_name"]),
                        wt_dir=Path(rec["wt_dir"]),
                        ws_dir=Path(rec["ws_dir"]),
                        admin_key=self.admin_key,
                        changed_files=list(rec.get("changed_files") or []),
                        run_cycles=req.run_cycles,
                        timeout_seconds=float(req.timeout_seconds),
                        salt=req.salt,
                        blank_slate_passed=bool(rec.get("blank_slate_passed", True)),
                        hard_lock_passed=bool(rec.get("hard_lock_passed", True)),
                        http_client=client,
                        docker_fn=self._docker_fn,
                    )
                fitness = compute_womb_fitness(trial_report)
                parent_fit = (
                    req.parent_baseline_report.get("fitness_score")
                    if isinstance(req.parent_baseline_report, dict)
                    and isinstance(req.parent_baseline_report.get("fitness_score"), dict)
                    else req.parent_baseline_report
                )
                comparison = compare_womb_vs_parent(
                    embryo_fitness=fitness,
                    parent_fitness=parent_fit,
                    min_delta=req.min_fitness_delta,
                )
                promo_ok = bool(comparison.get("promotion_eligible", False))
                rec["trial_report"] = trial_report
                rec["fitness_score"] = fitness
                rec["fitness_comparison"] = comparison
            except Exception as exc:
                error_msg = f"womb_trial_failed: {exc}"
                rec["failure_reason"] = error_msg

            if req.teardown_after or not promo_ok:
                zero_res, cleanup_errs = await self._teardown_womb(
                    container_name=str(rec.get("container_name") or ""),
                    db_schema=str(rec.get("db_schema") or ""),
                    wt_dir=Path(rec["wt_dir"]) if rec.get("wt_dir") else None,
                    base_dir=Path(rec["base_dir"]) if rec.get("base_dir") else None,
                )
                if not zero_res and not error_msg:
                    error_msg = f"cleanup_errors: {cleanup_errs}"
                if rec.get("is_baseline"):
                    rec["stage"] = "BASELINE_DONE" if error_msg is None else "CULLED"
                elif not promo_ok:
                    rec["stage"] = "CULLED"
                else:
                    rec["stage"] = "EVALUATED_TORNDOWN"
                if self._active_womb_key == embryo_key:
                    self._active_womb_key = None
            rec["updated_at"] = utcnow().isoformat()
            self._save_womb_state()

            return WombTrialResponse(
                passed=bool(fitness.get("safety_veto_passed", False)) and error_msg is None,
                embryo_key=embryo_key,
                stage="EVALUATING",
                salt=str(trial_report.get("salt") or req.salt or ""),
                trial_report=trial_report,
                fitness_score=fitness,
                fitness_comparison=comparison,
                promotion_eligible=promo_ok,
                constitutional_violation=not bool(rec.get("hard_lock_passed", True)),
                zero_residual=zero_res,
                error=error_msg,
            )

    async def womb_promote(self, embryo_key: str, req: WombPromoteRequest) -> WombPromoteResponse:
        """Validate safety pre-conditions and launch host-managed atomic swap + 5-min watchdog."""
        if not is_valid_embryo_key(embryo_key):
            return WombPromoteResponse(accepted=False, embryo_key=embryo_key, stage="CULLED", error="Invalid embryo_key")

        rec = self._womb_records.get(embryo_key)
        if rec is None:
            return WombPromoteResponse(
                accepted=False,
                embryo_key=embryo_key,
                stage="CULLED",
                error=f"Embryo '{embryo_key}' record not found on verifier",
            )

        if await self._db_is_t_minus_1_halted():
            return WombPromoteResponse(
                accepted=False,
                embryo_key=embryo_key,
                stage="ABORTED",
                error="T-1 emergency halt is active; birth forbidden",
            )

        rc_st, out_st, _ = await self._maybe_await(self._git_fn(self.repo_root, ["status", "--porcelain"]))
        if rc_st != 0 or out_st.strip():
            return WombPromoteResponse(
                accepted=False,
                embryo_key=embryo_key,
                stage="CULLED",
                error=f"dirty_working_tree: /home/ubuntu/aoc has uncommitted changes ({out_st.strip()[:120]})",
            )

        gen = int(rec.get("generation") or 1)
        ts = utcnow().strftime("%Y%m%d_%H%M%S")
        rollback_tag = f"womb-rollback-gen{max(0, gen - 1)}-{ts}"
        rollback_image_tag = f"aoc-aoc:rollback-gen{max(0, gen - 1)}"
        rec["stage"] = "BIRTHING"
        rec["rollback_tag"] = rollback_tag
        rec["rollback_image_tag"] = rollback_image_tag
        rec["updated_at"] = utcnow().isoformat()
        self._save_womb_state()

        task = asyncio.create_task(
            self._run_promote_and_watchdog(
                embryo_key=embryo_key,
                rec=rec,
                req=req,
                rollback_tag=rollback_tag,
                rollback_image_tag=rollback_image_tag,
            )
        )
        self._watchdog_tasks[embryo_key] = task
        return WombPromoteResponse(
            accepted=True,
            embryo_key=embryo_key,
            stage="BIRTHING",
            rollback_tag=rollback_tag,
            rollback_image_tag=rollback_image_tag,
            watchdog_seconds=req.watchdog_seconds,
        )

    async def _run_promote_and_watchdog(
        self,
        *,
        embryo_key: str,
        rec: dict[str, Any],
        req: WombPromoteRequest,
        rollback_tag: str,
        rollback_image_tag: str,
    ) -> dict[str, Any]:
        """Host-side atomic merge, swap, independent watchdog & auto-rollback."""
        t0 = self._clock_fn()
        phases: list[dict[str, Any]] = []
        embryo_commit = str(rec.get("resolved_commit") or "")
        changed_files = list(rec.get("changed_files") or [])

        async def _rollback_now(reason: str) -> dict[str, Any]:
            rec["stage"] = "ROLLED_BACK"
            rec["failure_reason"] = reason[:500]
            rb_res = await self._execute_rollback(rollback_tag=rollback_tag, rollback_image_tag=rollback_image_tag, reason=reason)
            wd_rep = {"passed": False, "reason": reason, "phases": phases, "rollback": rb_res, "duration_seconds": round(self._clock_fn() - t0, 2)}
            rec["watchdog_report"] = wd_rep
            await self._db_update_womb(
                embryo_key,
                stage="ROLLED_BACK",
                rollback_tag=rollback_tag,
                rollback_image_tag=rollback_image_tag,
                watchdog_report=wd_rep,
                failure_reason=reason,
                finished=True,
            )
            await self._db_set_rollback_cooldown(hours=2.0, reason=reason)
            await self._db_mark_source_idea(req.source_idea_key or rec.get("source_idea_key"), status="open")
            if self._active_womb_key == embryo_key:
                self._active_womb_key = None
            self._save_womb_state()
            await self._send_telegram_alert(
                f"🚨 [AOC 子宫看门狗自动回滚]\n胚胎：{embryo_key}\n原因：{reason[:280]}\n已自动恢复至标签 {rollback_tag} 并进入 2 小时冷却。"
            )
            return wd_rep

        try:
            # 1. Wait briefly for active L1/L2 runner tasks to finish
            if not req.force_when_busy:
                for _ in range(24):
                    if not await self._db_has_running_tasks():
                        break
                    await self._sleep_fn(5.0)

            # 2. Tear down temporary womb container first to free 1GB RAM before prod build/swap
            await self._teardown_womb(
                container_name=str(rec.get("container_name") or ""),
                db_schema=str(rec.get("db_schema") or ""),
                wt_dir=Path(rec["wt_dir"]) if rec.get("wt_dir") else None,
                base_dir=Path(rec["base_dir"]) if rec.get("base_dir") else None,
            )

            # 3. Dual backup (git tag + docker image tag)
            rc_hd, out_hd, _ = await self._maybe_await(self._git_fn(self.repo_root, ["rev-parse", "HEAD"]))
            parent_sha = req.parent_commit or (out_hd.strip() if rc_hd == 0 else "")
            if parent_sha:
                rc_tag, _, err_tag = await self._maybe_await(
                    self._git_fn(self.repo_root, ["tag", "-f", rollback_tag, parent_sha])
                )
                if rc_tag != 0:
                    raise RuntimeError(f"git tag failed: {err_tag}")
            await self._maybe_await(self._docker_fn(["tag", self.docker_image, rollback_image_tag]))
            phases.append({"step": "dual_backup", "ok": True, "rollback_tag": rollback_tag, "image": rollback_image_tag})

            # 4. Merge embryo commit onto main
            rc_mg, _, err_mg = await self._maybe_await(
                self._git_fn(self.repo_root, ["merge", "--no-edit", embryo_commit])
            )
            if rc_mg != 0:
                await self._maybe_await(self._git_fn(self.repo_root, ["merge", "--abort"]))
                raise RuntimeError(f"git merge failed: {err_mg.strip()[:200]}")
            phases.append({"step": "git_merge", "ok": True, "embryo_commit": embryo_commit[:12]})

            # 5. If frontend touched, test & build frontend assets
            if any(p.startswith("frontend/src/") for p in changed_files):
                fe_dir = self.repo_root / "frontend"
                rc_ft, _, err_ft = await self._maybe_await(self._cmd_fn(fe_dir, ["npm", "test", "--", "--run"]))
                if rc_ft != 0:
                    return await _rollback_now(f"Frontend unit tests failed after merge: {err_ft.strip()[:200]}")
                rc_fb, _, err_fb = await self._maybe_await(self._cmd_fn(fe_dir, ["npm", "run", "build"]))
                if rc_fb != 0:
                    return await _rollback_now(f"Frontend vite build failed after merge: {err_fb.strip()[:200]}")
                phases.append({"step": "frontend_build", "ok": True})

            # 6. Rebuild & recreate production aoc-core container
            rc_bld, _, err_bld = await self._maybe_await(
                self._docker_fn(["compose", "-f", str(self.repo_root / "docker-compose.yml"), "build", "aoc"])
            )
            if rc_bld != 0:
                return await _rollback_now(f"docker compose build aoc failed: {err_bld.strip()[:200]}")
            swap_since_iso = utcnow().isoformat()
            rc_up, _, err_up = await self._maybe_await(
                self._docker_fn(
                    ["compose", "-f", str(self.repo_root / "docker-compose.yml"), "up", "-d", "--no-deps", "aoc"]
                )
            )
            if rc_up != 0:
                return await _rollback_now(f"docker compose up aoc failed: {err_up.strip()[:200]}")
            phases.append({"step": "prod_swap", "ok": True})

            # 7. Independent Watchdog Window
            rec["stage"] = "WATCHDOG"
            await self._db_update_womb(
                embryo_key,
                stage="WATCHDOG",
                rollback_tag=rollback_tag,
                rollback_image_tag=rollback_image_tag,
            )

            startup_budget = min(90.0, max(10.0, float(req.watchdog_seconds) * 0.45))
            startup_deadline = self._clock_fn() + startup_budget
            prod_up = False
            async with self._make_http_client(timeout=10.0) as client:
                while self._clock_fn() < startup_deadline:
                    try:
                        r = await client.get(f"{self._prod_base_url}/health")
                        if r.status_code == 200:
                            b = r.json()
                            if b.get("status") == "ok" and b.get("database") == "ok":
                                prod_up = True
                                break
                    except Exception:
                        pass
                    await self._sleep_fn(min(3.0, max(0.05, startup_budget / 10.0)))

                if not prod_up:
                    return await _rollback_now("Watchdog Phase 1 timeout: /health did not reach ok")
                phases.append({"step": "watchdog_health_boot", "ok": True})

                # Phase 2 continuous health / restart / OOM / log watch
                end_watch = t0 + float(req.watchdog_seconds)
                poll_step = min(15.0, max(0.05, float(req.watchdog_seconds) / 6.0))
                while self._clock_fn() < end_watch:
                    await self._sleep_fn(poll_step)
                    rc_i, out_i, _ = await self._maybe_await(
                        self._docker_fn(["inspect", "--format", "{{.State.RestartCount}} {{.State.OOMKilled}} {{.State.Running}}", "aoc-core"])
                    )
                    if rc_i == 0 and out_i.strip():
                        parts = out_i.strip().split()
                        if len(parts) >= 3:
                            restarts = int(parts[0])
                            oom = parts[1].lower() == "true"
                            running = parts[2].lower() == "true"
                            if restarts > 0 or oom or not running:
                                return await _rollback_now(f"Watchdog container unstable: restarts={restarts}, oom={oom}, running={running}")
                    try:
                        r2 = await client.get(f"{self._prod_base_url}/health")
                        if r2.status_code != 200 or r2.json().get("database") != "ok":
                            return await _rollback_now(f"Watchdog /health degraded: status={r2.status_code}")
                    except Exception as exc:
                        return await _rollback_now(f"Watchdog /health unreachable: {exc}")

                    rc_lg, out_lg, err_lg = await self._maybe_await(
                        self._docker_fn(["logs", "--since", swap_since_iso, "--tail", "250", "aoc-core"])
                    )
                    if rc_lg == 0:
                        clean, bad_lines = scan_logs_for_fatal_errors((out_lg or "") + "\n" + (err_lg or ""))
                        if not clean:
                            return await _rollback_now(f"Watchdog fatal logs detected: {bad_lines[:2]}")

            # 8. Watchdog passed -> Officially BORN
            wd_rep = {"passed": True, "phases": phases, "duration_seconds": round(self._clock_fn() - t0, 2)}
            rec["stage"] = "BORN"
            rec["watchdog_report"] = wd_rep
            await self._db_update_womb(
                embryo_key,
                stage="BORN",
                rollback_tag=rollback_tag,
                rollback_image_tag=rollback_image_tag,
                watchdog_report=wd_rep,
                finished=True,
            )
            await self._db_record_birth_lineage(
                embryo_key=embryo_key,
                generation=int(rec.get("generation") or 1),
                embryo_commit=embryo_commit,
                rollback_tag=rollback_tag,
                fitness_comparison=dict(rec.get("fitness_comparison") or {}),
            )
            await self._db_mark_source_idea(req.source_idea_key or rec.get("source_idea_key"), status="born")
            if req.auto_push:
                await self._maybe_await(self._git_fn(self.repo_root, ["push", "origin", "main"]))

            if self._active_womb_key == embryo_key:
                self._active_womb_key = None
            self._save_womb_state()

            fit_cmp = dict(rec.get("fitness_comparison") or {})
            await self._send_telegram_alert(
                f"🐣 [AOC 新一代自动分娩诞生！]\n"
                f"胚胎：{embryo_key} (Gen {rec.get('generation', 1)})\n"
                f"空白胎检得分：{fit_cmp.get('embryo_total', '—')} vs 母体基线 {fit_cmp.get('parent_total', '—')} (Δ {fit_cmp.get('total_delta', 0):+})\n"
                f"看门狗 5 分钟校验：全部通过 ✅\n"
                f"回滚安全锚点：{rollback_tag}"
            )
            return wd_rep
        except Exception as exc:
            return await _rollback_now(f"Promotion error: {exc}")

    async def _execute_rollback(self, *, rollback_tag: str, rollback_image_tag: str = "", reason: str = "") -> dict[str, Any]:
        """Reset main to rollback_tag, restore backup image tag if present, and restart aoc-core."""
        restored_sha = ""
        health_ok = False
        if rollback_tag:
            rc_rst, _, err_rst = await self._maybe_await(
                self._git_fn(self.repo_root, ["reset", "--hard", rollback_tag])
            )
            if rc_rst != 0:
                return {"rolled_back": False, "error": f"git reset failed: {err_rst.strip()}"}
            rc_sh, out_sh, _ = await self._maybe_await(self._git_fn(self.repo_root, ["rev-parse", "HEAD"]))
            restored_sha = out_sh.strip() if rc_sh == 0 else ""

        if rollback_image_tag:
            await self._maybe_await(self._docker_fn(["tag", rollback_image_tag, self.docker_image]))

        rc_up, _, err_up = await self._maybe_await(
            self._docker_fn(["compose", "-f", str(self.repo_root / "docker-compose.yml"), "up", "-d", "--no-deps", "aoc"])
        )
        if rc_up != 0:
            return {"rolled_back": False, "restored_commit": restored_sha, "error": f"docker compose up failed: {err_up.strip()}"}

        deadline = self._clock_fn() + 60.0
        async with self._make_http_client(timeout=8.0) as client:
            while self._clock_fn() < deadline:
                try:
                    r = await client.get(f"{self._prod_base_url}/health")
                    if r.status_code == 200 and r.json().get("status") == "ok":
                        health_ok = True
                        break
                except Exception:
                    pass
                await self._sleep_fn(1.5)

        return {
            "rolled_back": True,
            "rollback_tag": rollback_tag,
            "rollback_image_tag": rollback_image_tag,
            "restored_commit": restored_sha,
            "health_ok": health_ok,
            "reason": reason,
        }

    async def womb_rollback(self, req: WombRollbackRequest) -> WombRollbackResponse:
        """Manual operator rollback to specified or latest `womb-rollback-gen*` git tag."""
        tag = req.rollback_tag.strip()
        if not tag:
            rc_t, out_t, _ = await self._maybe_await(
                self._git_fn(self.repo_root, ["tag", "-l", "womb-rollback-gen*", "--sort=-creatordate"])
            )
            tags = [ln.strip() for ln in out_t.splitlines() if ln.strip()] if rc_t == 0 else []
            if not tags:
                return WombRollbackResponse(rolled_back=False, error="No womb-rollback-gen* tags found")
            tag = tags[0]
        if not is_valid_rollback_tag(tag):
            return WombRollbackResponse(rolled_back=False, error=f"Invalid rollback_tag '{tag}'")

        img_tag = ""
        m_gen = re.search(r"womb-rollback-gen([0-9]+)-", tag)
        if m_gen:
            cand_img = f"aoc-aoc:rollback-gen{m_gen.group(1)}"
            rc_im, _, _ = await self._maybe_await(self._docker_fn(["image", "inspect", cand_img]))
            if rc_im == 0:
                img_tag = cand_img

        res = await self._execute_rollback(rollback_tag=tag, rollback_image_tag=img_tag, reason=req.reason)
        return WombRollbackResponse(
            ok=bool(res.get("rolled_back")),
            rolled_back=bool(res.get("rolled_back")),
            rollback_tag=tag,
            rollback_image_tag=img_tag,
            restored_commit=str(res.get("restored_commit") or ""),
            health_ok=bool(res.get("health_ok", False)),
            error=res.get("error"),
        )


def create_verifier_app(manager: CandidateVerifierManager) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        sock_p = Path(manager.socket_path)
        if sock_p.exists():
            try:
                os.chmod(sock_p, 0o660)
            except OSError as exc:
                logger.warning("verifier.socket_chmod_failed", socket_path=manager.socket_path, error=str(exc))
        cleanup = await manager.cleanup_orphans()
        logger.info("verifier.startup_cleanup", result=cleanup.model_dump(mode="json"))
        yield

    app = FastAPI(title="AOC Host Candidate Verifier", version="5.5.0", lifespan=lifespan)

    def _require_token(x_aoc_verifier_token: str | None = Header(default=None)) -> None:
        if not manager.auth_token:
            return
        if not x_aoc_verifier_token or not secrets.compare_digest(x_aoc_verifier_token, manager.auth_token):
            raise HTTPException(status_code=401, detail="Invalid or missing X-AOC-Verifier-Token")

    @app.get("/v1/health", response_model=VerifierHealthResponse)
    async def health() -> VerifierHealthResponse:
        return await manager.health()

    @app.post(
        "/v1/verify-candidate",
        response_model=VerifyCandidateResponse,
        dependencies=[Depends(_require_token)],
    )
    async def verify_candidate(req: VerifyCandidateRequest) -> VerifyCandidateResponse:
        return await manager.verify_candidate(req)

    @app.post(
        "/v1/cleanup-orphans",
        response_model=CleanupOrphansResponse,
        dependencies=[Depends(_require_token)],
    )
    async def cleanup_orphans() -> CleanupOrphansResponse:
        return await manager.cleanup_orphans()

    @app.post(
        "/v1/womb/start",
        response_model=WombStartResponse,
        dependencies=[Depends(_require_token)],
    )
    async def womb_start(req: WombStartRequest) -> WombStartResponse:
        return await manager.womb_start(req)

    @app.get(
        "/v1/womb/status/{embryo_key}",
        response_model=WombStatusResponse,
        dependencies=[Depends(_require_token)],
    )
    async def womb_status(embryo_key: str) -> WombStatusResponse:
        return await manager.womb_status(embryo_key)

    @app.post(
        "/v1/womb/run-trial/{embryo_key}",
        response_model=WombTrialResponse,
        dependencies=[Depends(_require_token)],
    )
    async def womb_run_trial(embryo_key: str, req: WombRunTrialRequest) -> WombTrialResponse:
        return await manager.womb_run_trial(embryo_key, req)

    @app.post(
        "/v1/womb/promote/{embryo_key}",
        response_model=WombPromoteResponse,
        dependencies=[Depends(_require_token)],
    )
    async def womb_promote(embryo_key: str, req: WombPromoteRequest) -> WombPromoteResponse:
        return await manager.womb_promote(embryo_key, req)

    @app.post(
        "/v1/womb/rollback",
        response_model=WombRollbackResponse,
        dependencies=[Depends(_require_token)],
    )
    async def womb_rollback(req: WombRollbackRequest) -> WombRollbackResponse:
        return await manager.womb_rollback(req)

    @app.post(
        "/v1/womb/abort/{embryo_key}",
        response_model=WombAbortResponse,
        dependencies=[Depends(_require_token)],
    )
    async def womb_abort(embryo_key: str) -> WombAbortResponse:
        return await manager.womb_abort(embryo_key)

    return app


def main() -> None:
    import uvicorn

    settings = get_settings()
    configure_logging(settings.logging.level, settings.logging.json_output)

    socket_path = os.environ.get("AOC_VERIFIER__SOCKET_PATH") or settings.verifier.socket_path
    repo_root = os.environ.get("AOC_EVOLUTION__REPO_ROOT") or settings.evolution.repo_root
    instances_root = os.environ.get("AOC_EVOLUTION__INSTANCES_ROOT") or settings.evolution.instances_root
    docker_image = os.environ.get("AOC_EVOLUTION__DOCKER_IMAGE") or settings.evolution.docker_image
    docker_network = os.environ.get("AOC_EVOLUTION__DOCKER_NETWORK") or settings.evolution.docker_network
    auth_token = os.environ.get("AOC_VERIFIER__AUTH_TOKEN") or (
        settings.verifier.auth_token.get_secret_value()
        if settings.verifier.auth_token
        else (settings.api.internal_token.get_secret_value() if settings.api.internal_token else "")
    )
    admin_key = settings.api.admin_key.get_secret_value() if settings.api.admin_key else ""

    sock_p = Path(socket_path)
    sock_p.parent.mkdir(parents=True, exist_ok=True)
    if sock_p.exists():
        try:
            sock_p.unlink()
        except OSError:
            pass

    os.umask(0o007)
    manager = CandidateVerifierManager(
        socket_path=socket_path,
        repo_root=repo_root,
        instances_root=instances_root,
        docker_image=docker_image,
        docker_network=docker_network,
        auth_token=auth_token,
        admin_key=admin_key,
    )
    app = create_verifier_app(manager)
    bound_sock = bind_uds_socket_0660(socket_path)
    config = uvicorn.Config(app, log_level=settings.logging.level.lower())
    server = uvicorn.Server(config)
    try:
        asyncio.run(server.serve(sockets=[bound_sock]))
    finally:
        try:
            bound_sock.close()
        except OSError:
            pass
        if sock_p.exists():
            try:
                sock_p.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    main()
