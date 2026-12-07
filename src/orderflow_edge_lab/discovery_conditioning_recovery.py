"""Recover a discovery conditioning epoch without replacing its frozen provenance."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from orderflow_edge_lab.conditioned_experiment_v1 import verify_conditioned_experiment_v1
from orderflow_edge_lab.state_candidate_registry_v1 import verify_state_candidate_registry_v1
from orderflow_edge_lab.state_threshold_freeze_v1 import verify_state_threshold_freeze_v1
from orderflow_edge_lab.strategy_conditioning_registry_binding_v1 import (
    verify_registry_bound_conditioning_freeze_v1,
)
from orderflow_edge_lab.strategy_state_mapping_v1 import verify_strategy_state_mapping_v1

BINDING = "strategy_conditioning_registry_binding_v1.json"
THRESHOLD = "state_threshold_freeze_v1.json"
MAPPING = "strategy_state_mapping_v1.json"
CONDITIONED = "conditioned_experiment_v1.json"
REGISTRY = "state_candidate_registry_v1.json"
PROVENANCE_FILES = (BINDING, THRESHOLD, MAPPING)
IDENTITY_KEYS = ("research_family", "feature", "target")


def _load(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return value


def _identity(value: Any) -> tuple[str, ...] | None:
    if not isinstance(value, dict):
        return None
    parts = tuple(value.get(key) for key in IDENTITY_KEYS)
    return parts if all(isinstance(part, str) and part for part in parts) else None


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def recover_conditioning_epoch(history: Path, registry_path: Path) -> dict[str, Any]:
    registry = _load(registry_path)
    if not verify_state_candidate_registry_v1(registry):
        raise ValueError("Current candidate registry failed integrity verification")

    frozen: dict[str, list[Path]] = {}
    observed: set[str] = set()
    for path in sorted(history.glob(f"*/{MAPPING}")):
        report = _load(path)
        if not verify_strategy_state_mapping_v1(report):
            raise ValueError(f"{path}: invalid conditioning mapping manifest")
        status = report.get("status")
        if status == "frozen":
            frozen.setdefault(report["manifest_sha256"], []).append(path.parent)
        elif status not in {"waiting_for_frozen_state_threshold", "unsupported_for_v1_mapping"}:
            raise ValueError(f"{path}: unrecognized conditioning mapping status {status!r}")

    for path in sorted(history.glob(f"*/{CONDITIONED}")):
        report = _load(path)
        if not verify_conditioned_experiment_v1(report):
            raise ValueError(f"{path}: invalid conditioned report manifest")
        status = report.get("status")
        if status == "evaluated_research_only":
            manifest = report.get("strategy_state_mapping_manifest_sha256")
            if (
                not isinstance(manifest, str)
                or len(manifest) != 64
                or any(c not in "0123456789abcdef" for c in manifest)
            ):
                raise ValueError(f"{path}: evaluated conditioned report has no valid epoch hash")
            observed.add(manifest)
        elif status != "waiting_for_frozen_strategy_state_mapping":
            raise ValueError(f"{path}: unrecognized conditioned report status {status!r}")

    manifests = sorted(set(frozen) | observed)
    if not manifests:
        return {"status": "NO_PRIOR_FROZEN_EPOCH", "epoch_manifests": []}
    if len(manifests) != 1:
        return {"status": "BLOCKED_MULTIPLE_EPOCHS", "epoch_manifests": manifests}

    manifest = manifests[0]
    locked = _identity(registry.get("locked_candidate"))
    for directory in frozen.get(manifest, []):
        binding_path = directory / BINDING
        threshold_path = directory / THRESHOLD
        if not binding_path.is_file() or not threshold_path.is_file():
            continue
        mapping = _load(directory / MAPPING)
        threshold = _load(threshold_path)
        binding = _load(binding_path)
        if (
            locked is None
            or not verify_state_threshold_freeze_v1(threshold)
            or not verify_registry_bound_conditioning_freeze_v1(binding)
            or threshold.get("status") != "frozen"
            or binding.get("status") != "frozen"
            or mapping.get("state_threshold_file_sha256") != _file_sha256(threshold_path)
            or threshold.get("registry_binding_file_sha256") != _file_sha256(binding_path)
            or _identity(mapping.get("state_hypothesis")) != locked
            or _identity(threshold.get("state_hypothesis")) != locked
            or _identity(binding.get("locked_candidate")) != locked
        ):
            continue
        return {
            "status": "REUSE_VERIFIED_EPOCH",
            "epoch_manifests": manifests,
            "source": str(directory),
        }
    return {"status": "BLOCKED_MISSING_OR_INVALID_PROVENANCE", "epoch_manifests": manifests}
