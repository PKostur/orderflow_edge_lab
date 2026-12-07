from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from orderflow_edge_lab.discovery_conditioning_recovery import (
    BINDING,
    CONDITIONED,
    MAPPING,
    REGISTRY,
    THRESHOLD,
    recover_conditioning_epoch,
)


def _signed(path, experiment, fields, digest_key="manifest_sha256"):
    value = {"experiment": experiment, **fields}
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    value[digest_key] = hashlib.sha256(canonical.encode()).hexdigest()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")
    return value[digest_key], hashlib.sha256(path.read_bytes()).hexdigest()


class ConditioningRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.history = self.root / "history"
        self.registry = self.root / REGISTRY
        self.candidate = {
            "research_family": "liquidity_stability_deterioration",
            "feature": "spread_bps",
            "target": "future_spread_bps_5s",
        }
        self._write_registry(self.candidate)

    def _write_registry(self, candidate):
        _signed(
            self.registry,
            "state_candidate_registry_v1",
            {"locked_candidate": candidate},
            "registry_sha256",
        )

    def _waiting(self):
        _signed(
            self.history / "waiting" / MAPPING,
            "strategy_state_mapping_v1",
            {"status": "waiting_for_frozen_state_threshold", "strategy_state_mapping": None},
        )

    def _evaluated(self, manifest, directory="migration"):
        _signed(
            self.history / directory / CONDITIONED,
            "strategy_conditioned_experiment_v1",
            {
                "status": "evaluated_research_only",
                "strategy_state_mapping_manifest_sha256": manifest,
            },
        )

    def _frozen(self):
        directory = self.history / "frozen"
        _, binding_hash = _signed(
            directory / BINDING,
            "strategy_conditioning_registry_binding_v1",
            {"status": "frozen", "locked_candidate": self.candidate},
        )
        _, threshold_hash = _signed(
            directory / THRESHOLD,
            "state_threshold_freeze_v1",
            {
                "status": "frozen",
                "state_hypothesis": self.candidate,
                "registry_binding_file_sha256": binding_hash,
            },
        )
        manifest, _ = _signed(
            directory / MAPPING,
            "strategy_state_mapping_v1",
            {
                "status": "frozen",
                "state_hypothesis": self.candidate,
                "state_threshold_file_sha256": threshold_hash,
            },
        )
        return manifest

    def _recover(self):
        return recover_conditioning_epoch(self.history, self.registry)

    def test_waiting_placeholder_is_not_an_epoch(self):
        self._waiting()
        self.assertEqual(self._recover()["status"], "NO_PRIOR_FROZEN_EPOCH")

    def test_migrated_evaluated_report_blocks_refreeze_without_provenance(self):
        self._waiting()
        manifest = "1" * 64
        self._evaluated(manifest)
        result = self._recover()
        self.assertEqual(result["status"], "BLOCKED_MISSING_OR_INVALID_PROVENANCE")
        self.assertEqual(result["epoch_manifests"], [manifest])

    def test_reuses_exact_verified_provenance_only(self):
        self._waiting()
        self._evaluated(self._frozen())
        self.assertEqual(self._recover()["status"], "REUSE_VERIFIED_EPOCH")

    def test_wrong_candidate_blocks_reuse(self):
        self._evaluated(self._frozen())
        self._write_registry({**self.candidate, "target": "different_target"})
        self.assertEqual(self._recover()["status"], "BLOCKED_MISSING_OR_INVALID_PROVENANCE")

    def test_changed_threshold_bytes_block_reuse(self):
        self._evaluated(self._frozen())
        threshold = self.history / "frozen" / THRESHOLD
        threshold.write_text(threshold.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        self.assertEqual(self._recover()["status"], "BLOCKED_MISSING_OR_INVALID_PROVENANCE")

    def test_two_frozen_manifest_hashes_are_not_pooled(self):
        self._evaluated(self._frozen())
        self._evaluated("2" * 64, directory="other_migration")
        self.assertEqual(self._recover()["status"], "BLOCKED_MULTIPLE_EPOCHS")

    def test_tampered_waiting_mapping_is_not_ignored(self):
        self._waiting()
        path = self.history / "waiting" / MAPPING
        content = path.read_text(encoding="utf-8").replace("threshold", "candidate")
        path.write_text(content, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid conditioning mapping manifest"):
            self._recover()
