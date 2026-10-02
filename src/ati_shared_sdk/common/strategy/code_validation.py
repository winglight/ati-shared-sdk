"""Fail-closed validation for Python strategy source before it is loaded."""

from __future__ import annotations

import ast
from dataclasses import dataclass, replace
import hashlib
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Lock


LOGGER = logging.getLogger(__name__)
DEFAULT_VALIDATION_TIMEOUT_SECONDS = 8.0


@dataclass(frozen=True, slots=True)
class StrategyCodeValidation:
    valid: bool
    path: Path
    module: str
    digest: str
    strategy_classes: tuple[str, ...] = ()
    error_code: str | None = None
    error: str | None = None


_CACHE: dict[tuple[str, str, str], StrategyCodeValidation] = {}
_CACHE_LOCK = Lock()


def _invalid(
    path: Path,
    module: str,
    digest: str,
    code: str,
    message: str,
) -> StrategyCodeValidation:
    result = StrategyCodeValidation(
        valid=False,
        path=path,
        module=module,
        digest=digest,
        error_code=code,
        error=message[:2000],
    )
    LOGGER.warning(
        "Rejected strategy source '%s': %s",
        path,
        result.error,
        extra={
            "event": "strategy.source.rejected",
            "strategy_module": module,
            "strategy_path": str(path),
            "reason_code": code,
        },
    )
    return result


def validate_strategy_file(
    path: Path,
    module: str,
    *,
    timeout_seconds: float = DEFAULT_VALIDATION_TIMEOUT_SECONDS,
) -> StrategyCodeValidation:
    """Validate syntax, importability and the strategy constructor contract.

    Runtime execution happens in a child process so a broken import cannot crash
    or block the API process. Results are cached by the exact source digest.
    """

    resolved = path.resolve()
    try:
        source_bytes = resolved.read_bytes()
    except (OSError, ValueError) as exc:
        return _invalid(resolved, module, "", "read_failed", str(exc))
    digest = hashlib.sha256(source_bytes).hexdigest()
    cache_key = (str(resolved), module, digest)
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
    if cached is not None:
        return cached

    try:
        source = source_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        result = _invalid(resolved, module, digest, "invalid_encoding", str(exc))
    else:
        try:
            ast.parse(source, filename=str(resolved))
        except SyntaxError as exc:
            result = _invalid(resolved, module, digest, "syntax_error", str(exc))
        else:
            command = [
                sys.executable,
                "-m",
                "ati_shared_sdk.common.strategy.validation_worker",
                str(resolved),
                module,
            ]
            try:
                environment = os.environ.copy()
                package_root = resolved
                for _ in module.split("."):
                    package_root = package_root.parent
                sdk_source_root = Path(__file__).resolve().parents[3]
                python_paths = [
                    str(package_root),
                    str(sdk_source_root),
                    *[str(Path.cwd()) if item == "" else item for item in sys.path],
                ]
                inherited_path = environment.get("PYTHONPATH")
                if inherited_path:
                    python_paths.append(inherited_path)
                environment["PYTHONPATH"] = os.pathsep.join(
                    item for item in python_paths if isinstance(item, str) and item
                )
                completed = subprocess.run(
                    command,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=max(float(timeout_seconds), 0.1),
                    env=environment,
                )
            except subprocess.TimeoutExpired:
                result = _invalid(
                    resolved,
                    module,
                    digest,
                    "probe_timeout",
                    f"runtime probe exceeded {timeout_seconds:g} seconds",
                )
            except OSError as exc:
                result = _invalid(resolved, module, digest, "probe_failed", str(exc))
            else:
                try:
                    payload = json.loads(completed.stdout)
                except (TypeError, ValueError) as exc:
                    diagnostic = (completed.stderr or completed.stdout or str(exc))[-2000:]
                    result = _invalid(
                        resolved, module, digest, "invalid_probe_response", diagnostic
                    )
                else:
                    if completed.returncode != 0 or payload.get("valid") is not True:
                        message = str(payload.get("error") or "runtime probe failed")
                        output = str(payload.get("output") or "").strip()
                        if output:
                            message = f"{message}; output: {output}"
                        result = _invalid(
                            resolved,
                            module,
                            digest,
                            str(payload.get("error_type") or "runtime_probe_failed"),
                            message,
                        )
                    else:
                        classes = payload.get("strategy_classes") or []
                        result = StrategyCodeValidation(
                            valid=True,
                            path=resolved,
                            module=module,
                            digest=digest,
                            strategy_classes=tuple(
                                item for item in classes if isinstance(item, str) and item
                            ),
                        )
    with _CACHE_LOCK:
        _CACHE[cache_key] = result
    return result


def source_matches_validation(result: StrategyCodeValidation) -> bool:
    """Return whether the source is unchanged since it passed validation."""

    if not result.valid:
        return False
    try:
        digest = hashlib.sha256(result.path.read_bytes()).hexdigest()
    except OSError:
        return False
    return digest == result.digest


def publish_validated_strategy_source(
    source: str | bytes,
    target: Path,
    module: str,
    *,
    timeout_seconds: float = DEFAULT_VALIDATION_TIMEOUT_SECONDS,
) -> StrategyCodeValidation:
    """Atomically publish uploaded source only after the shared runtime probe passes."""

    target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = source.encode("utf-8") if isinstance(source, str) else source
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".strategy-upload-",
            suffix=".py",
            dir=target.parent,
            delete=False,
        ) as temporary:
            temporary.write(payload)
            temporary.flush()
            temporary_path = Path(temporary.name)
        result = validate_strategy_file(
            temporary_path,
            module,
            timeout_seconds=timeout_seconds,
        )
        if not result.valid or not source_matches_validation(result):
            return result
        os.chmod(temporary_path, 0o644)
        os.replace(temporary_path, target)
        temporary_path = None
        return replace(result, path=target)
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass
