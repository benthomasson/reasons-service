"""Tests for the nogood_claims foreign-key join table (issue #29).

Covers referential integrity that the old `nogoods.claim_ids` JSONB array
could not enforce:
  - linking a nogood to claims through rows in `nogood_claims`
  - composite foreign keys reject references to missing claims/nogoods
  - ON DELETE CASCADE removes join rows when a claim or nogood is deleted
  - the unique constraint prevents duplicate links
"""

import uuid

import pytest
from sqlalchemy import create_engine, delete, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from reasons_service.db.models import Base, Claim, Domain, Nogood, nogood_claims


DOMAIN_ID = uuid.uuid4()
OTHER_DOMAIN_ID = uuid.uuid4()


@pytest.fixture
def engine(tmp_path):
    """Create a fresh SQLite database with all model tables and FKs on."""
    test_engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(test_engine, "connect")
    def _fk_pragma(dbapi_conn, _connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(test_engine)
    yield test_engine
    test_engine.dispose()


def _seed(engine, domain_id=DOMAIN_ID, claim_ids=("claim-1", "claim-2"), nogood_id="ng-1"):
    """Insert a domain, its claims, and one nogood."""
    with Session(engine) as session:
        session.add(Domain(id=domain_id, name=f"domain-{domain_id.hex[:8]}",
                           description="test domain"))
        session.add_all(
            Claim(id=cid, domain_id=domain_id, text=f"text of {cid}")
            for cid in claim_ids
        )
        session.add(Nogood(id=nogood_id, domain_id=domain_id, description="contradiction"))
        session.commit()


def test_nogoods_no_longer_has_claim_ids_column(engine):
    """The JSON claim_ids column is gone; links live in nogood_claims."""
    with engine.connect() as conn:
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(nogoods)")}
    assert "claim_ids" not in columns
    assert {"id", "domain_id", "description"} <= columns


def test_join_table_links_nogood_to_claims(engine):
    """Claims are linked through FK rows instead of a JSON array."""
    _seed(engine)
    with Session(engine) as session:
        session.execute(
            nogood_claims.insert(),
            [
                {"nogood_id": "ng-1", "domain_id": DOMAIN_ID, "claim_id": "claim-1"},
                {"nogood_id": "ng-1", "domain_id": DOMAIN_ID, "claim_id": "claim-2"},
            ],
        )
        session.commit()
        rows = session.execute(
            select(nogood_claims.c.claim_id)
            .where(nogood_claims.c.nogood_id == "ng-1",
                   nogood_claims.c.domain_id == DOMAIN_ID)
            .order_by(nogood_claims.c.claim_id)
        ).scalars().all()
    assert rows == ["claim-1", "claim-2"]


def test_join_requires_existing_claim(engine):
    """Referential integrity: cannot link a nogood to a missing claim."""
    _seed(engine)
    with pytest.raises(IntegrityError):
        with Session(engine) as session:
            session.execute(
                nogood_claims.insert(),
                {"nogood_id": "ng-1", "domain_id": DOMAIN_ID, "claim_id": "missing-claim"},
            )
            session.commit()


def test_join_requires_existing_nogood(engine):
    """Referential integrity: cannot link a missing nogood to a claim."""
    _seed(engine)
    with pytest.raises(IntegrityError):
        with Session(engine) as session:
            session.execute(
                nogood_claims.insert(),
                {"nogood_id": "missing-ng", "domain_id": DOMAIN_ID, "claim_id": "claim-1"},
            )
            session.commit()


def test_deleting_nogood_cascades_to_join_rows(engine):
    _seed(engine)
    with Session(engine) as session:
        session.execute(
            nogood_claims.insert(),
            [
                {"nogood_id": "ng-1", "domain_id": DOMAIN_ID, "claim_id": "claim-1"},
                {"nogood_id": "ng-1", "domain_id": DOMAIN_ID, "claim_id": "claim-2"},
            ],
        )
        session.execute(
            delete(Nogood).where(Nogood.id == "ng-1", Nogood.domain_id == DOMAIN_ID)
        )
        session.commit()
        remaining = session.execute(select(nogood_claims)).scalars().all()
    assert remaining == []


def test_deleting_claim_cascades_to_join_rows(engine):
    _seed(engine)
    with Session(engine) as session:
        session.execute(
            nogood_claims.insert(),
            [
                {"nogood_id": "ng-1", "domain_id": DOMAIN_ID, "claim_id": "claim-1"},
                {"nogood_id": "ng-1", "domain_id": DOMAIN_ID, "claim_id": "claim-2"},
            ],
        )
        session.execute(
            delete(Claim).where(Claim.id == "claim-1", Claim.domain_id == DOMAIN_ID)
        )
        session.commit()
        remaining = session.execute(select(nogood_claims.c.claim_id)).scalars().all()
    assert remaining == ["claim-2"]


def test_duplicate_link_rejected(engine):
    """The unique constraint prevents duplicate (nogood, domain, claim) rows."""
    _seed(engine)
    with Session(engine) as session:
        session.execute(
            nogood_claims.insert(),
            {"nogood_id": "ng-1", "domain_id": DOMAIN_ID, "claim_id": "claim-1"},
        )
        session.commit()

    with pytest.raises(IntegrityError):
        with Session(engine) as session:
            session.execute(
                nogood_claims.insert(),
                {"nogood_id": "ng-1", "domain_id": DOMAIN_ID, "claim_id": "claim-1"},
            )
            session.commit()


def test_same_claim_id_in_different_domains(engine):
    """Composite keys keep per-domain rows independent."""
    _seed(engine)
    _seed(engine, domain_id=OTHER_DOMAIN_ID)
    with Session(engine) as session:
        session.execute(
            nogood_claims.insert(),
            [
                {"nogood_id": "ng-1", "domain_id": DOMAIN_ID, "claim_id": "claim-1"},
                {"nogood_id": "ng-1", "domain_id": OTHER_DOMAIN_ID, "claim_id": "claim-1"},
            ],
        )
        session.commit()
        count = len(
            session.execute(
                select(nogood_claims).where(nogood_claims.c.claim_id == "claim-1")
            ).scalars().all()
        )
    assert count == 2


def test_models_expose_claim_and_join_table():
    """The SQLAlchemy metadata includes the Claim model and join table."""
    assert Claim.__tablename__ == "claims"
    assert nogood_claims.name == "nogood_claims"
    assert "nogood_claims" in Base.metadata.tables
    assert "claims" in Base.metadata.tables
    # Nogood no longer carries the JSON claim_ids column
    assert not hasattr(Nogood, "claim_ids")
