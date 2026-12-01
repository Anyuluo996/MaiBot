"""[fork-patch] 画像快照保留策略单元测试。"""
from __future__ import annotations

from pathlib import Path

import pytest

from src.A_memorix.core.storage.metadata_store import MetadataStore


def _insert_snapshot(store: MetadataStore, person_id: str, version: int) -> None:
    cursor = store._conn.cursor()
    cursor.execute(
        """
        INSERT INTO person_profile_snapshots (
            person_id, profile_version, profile_text, aliases_json,
            relation_edges_json, vector_evidence_json, evidence_ids_json,
            fact_claim_ids_json, evidence_fingerprint, updated_at, expires_at, source_note
        ) VALUES (?, ?, 'text', '[]', '[]', '[]', '[]', '[]', '', ?, 0, '')
        """,
        (person_id, version, float(version)),
    )
    store._conn.commit()


def test_prune_keeps_latest_versions(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    store.connect()
    for version in range(1, 9):
        _insert_snapshot(store, "person-a", version)
    for version in range(1, 3):
        _insert_snapshot(store, "person-b", version)

    deleted = store.prune_person_profile_snapshots(keep_latest=5)

    assert deleted == 3
    cursor = store._conn.cursor()
    remaining_a = [
        row[0]
        for row in cursor.execute(
            "SELECT profile_version FROM person_profile_snapshots "
            "WHERE person_id='person-a' ORDER BY profile_version"
        ).fetchall()
    ]
    assert remaining_a == [4, 5, 6, 7, 8]
    remaining_b = cursor.execute(
        "SELECT COUNT(*) FROM person_profile_snapshots WHERE person_id='person-b'"
    ).fetchone()[0]
    assert remaining_b == 2


def test_prune_idempotent_and_validation(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    store.connect()
    for version in range(1, 4):
        _insert_snapshot(store, "person-c", version)
    assert store.prune_person_profile_snapshots(keep_latest=5) == 0
    assert store.prune_person_profile_snapshots(keep_latest=5) == 0
    with pytest.raises(ValueError):
        store.prune_person_profile_snapshots(keep_latest=0)
