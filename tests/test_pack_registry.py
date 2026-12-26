"""Pack registry service: validate / publish / idempotency / conflicts / list / deprecate."""
from __future__ import annotations

import pytest
import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.db import Base
from app.errors import AppError, ErrorCode
from app.models import PackRegistry, RuntimeAuditLog
from app.v1.pack.registry import PackRegistryService
from test_manifest import default_docs, default_platforms, write_pack


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


def test_publish_idempotent_and_definitions_snapshot(db, tmp_path):
    pack_dir = write_pack(tmp_path / "pack")
    svc = PackRegistryService(db)

    report = svc.validate_dir(pack_dir)
    assert report["valid"] is True

    pack = svc.publish(pack_dir)
    assert pack.pack_id == "TEST" and pack.version == "1.0.0"
    assert pack.status == "published"
    assert pack.manifest_checksum == report["checksum"]
    assert pack.counts["tables"] == 2
    assert pack.published_at is not None
    assert "entities" in pack.manifest["definitions"]
    assert pack.manifest["definitions"]["entities"]["entities"][0]["key"] == "test_project"
    assert PackRegistryService.get_definitions(pack)["forms"]["forms"][0]["key"] == "F1"

    # republishing identical content is idempotent
    again = svc.publish(pack_dir)
    assert again.id == pack.id
    assert db.query(PackRegistry).count() == 1
    assert db.query(RuntimeAuditLog).filter_by(action="pack.publish").count() == 1

    # stored definitions are a snapshot; source edits after publish do not mutate registry
    edit_source = default_docs()
    edit_source["entities"]["entities"][0]["label"] = "源文件改名"
    (pack_dir / "entities.yaml").write_text(
        yaml.safe_dump(edit_source["entities"], allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    db.refresh(pack)
    assert svc.get_pack("TEST", "1.0.0").manifest["definitions"]["entities"]["entities"][0]["label"] == "测试项目"

    # same version, different content -> checksum mismatch
    changed = write_pack(tmp_path / "pack_changed", docs_overrides={
        "entities": {**edit_source["entities"]},
    })
    with pytest.raises(AppError) as ei:
        svc.publish(changed)
    assert ei.value.code == ErrorCode.PACK_CHECKSUM_MISMATCH
    assert ei.value.status_code == 409
    assert db.query(PackRegistry).count() == 1


def test_publish_rejects_invalid_and_blocked_packs(db, tmp_path):
    svc = PackRegistryService(db)
    invalid = write_pack(tmp_path / "invalid", manifest_overrides={"version": "1.0"})
    with pytest.raises(AppError) as ei:
        svc.publish(invalid)
    assert ei.value.code == ErrorCode.VALIDATION_ERROR
    assert ei.value.status_code == 422
    assert ei.value.details["errors"]

    blocked_platforms = default_platforms()
    blocked_platforms["dingtalk"]["capabilities_required"].append("nonexistent.cap")
    blocked = write_pack(tmp_path / "blocked", manifest_overrides={"platforms": blocked_platforms})
    with pytest.raises(AppError) as ei2:
        svc.publish(blocked)
    assert ei2.value.code == ErrorCode.PACK_INCOMPATIBLE
    assert ei2.value.status_code == 422
    assert ei2.value.details["blockers"]
    assert db.query(PackRegistry).count() == 0


def test_list_get_deprecate(db, tmp_path):
    svc = PackRegistryService(db)
    svc.publish(write_pack(tmp_path / "v1", version="1.0.0"))
    svc.publish(write_pack(tmp_path / "v2", version="1.1.0"))

    assert [(p.pack_id, p.version, p.status) for p in svc.list_packs()] == [
        ("TEST", "1.1.0", "published"),
        ("TEST", "1.0.0", "published"),
    ]
    assert [p.version for p in svc.list_packs(status="published")] == ["1.1.0", "1.0.0"]
    assert svc.list_packs(status="deprecated") == []

    assert svc.get_pack("TEST").version == "1.1.0"
    assert svc.get_pack("TEST", "1.0.0").version == "1.0.0"
    with pytest.raises(AppError) as ei:
        svc.get_pack("TEST", "9.9.9")
    assert ei.value.code == ErrorCode.PACK_NOT_FOUND
    assert ei.value.status_code == 404

    deprecated = svc.deprecate("TEST", "1.0.0")
    assert deprecated.status == "deprecated"
    again = svc.deprecate("TEST", "1.0.0")
    assert again.status == "deprecated"
    assert [p.version for p in svc.list_packs(status="deprecated")] == ["1.0.0"]
    assert [p.version for p in svc.list_packs(status="published")] == ["1.1.0"]
    with pytest.raises(AppError) as ei2:
        svc.get_pack("TEST", "1.0.0", status="published")
    assert ei2.value.code == ErrorCode.PACK_NOT_FOUND
    assert db.query(RuntimeAuditLog).filter_by(action="pack.deprecate").count() == 1

def test_list_packs_puts_mold_last(db, tmp_path):
    svc = PackRegistryService(db)
    for pack_id in ("MOLD", "TEXT", "DSGN", "CHGR"):
        svc.publish(write_pack(tmp_path / pack_id.lower(),
                               manifest_overrides={"pack_id": pack_id, "name": pack_id}))
    assert [p.pack_id for p in svc.list_packs()] == ["TEXT", "CHGR", "DSGN", "MOLD"]
