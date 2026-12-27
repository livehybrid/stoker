"""Alembic boot-migration adoption tests (``server.migrate.run_migrations``).

The control plane shipped on ``create_all``. These prove the migration wiring:

* a fresh DB is built and left Alembic-managed at head;
* a legacy ``create_all`` schema (the live DB's shape) is adopted WITHOUT
  replaying DDL or losing data;
* ``run_migrations`` is idempotent;
* the baseline migration itself builds the schema via a plain ``alembic upgrade``
  (the CLI path).
"""
from __future__ import annotations

import os

from sqlalchemy import inspect, select, text

from server import db as db_mod


def _use(tmp_path, name):
    # type: (object, str) -> str
    url = "sqlite:///%s" % (tmp_path / name)
    db_mod.configure(url)
    return url


def _tables():
    # type: () -> set
    return set(inspect(db_mod.get_engine()).get_table_names())


def _head_rev():
    # type: () -> object
    with db_mod.get_engine().connect() as c:
        return c.execute(text("select version_num from alembic_version")).scalar()


def test_fresh_db_is_migrated_and_managed(tmp_path):
    _use(tmp_path, "fresh.db")
    from server.migrate import run_migrations

    run_migrations()
    assert {"runs", "specs", "targets", "api_tokens", "alembic_version"} <= _tables()
    assert _head_rev()  # non-null: managed at head


def test_legacy_create_all_db_is_adopted_without_data_loss(tmp_path):
    _use(tmp_path, "legacy.db")
    # Simulate the live DB: schema from create_all, no alembic_version, data present.
    db_mod.create_all()
    assert "alembic_version" not in _tables()
    from server.models import Fleet

    with db_mod.SessionLocal() as s:
        s.add(Fleet(name="keep-me", driver="fake", config_json={}))
        s.commit()

    from server.migrate import run_migrations

    run_migrations()

    assert "alembic_version" in _tables()  # now managed
    assert _head_rev()
    with db_mod.SessionLocal() as s:
        names = [f.name for f in s.execute(select(Fleet)).scalars().all()]
    assert "keep-me" in names  # adopted in place, not rebuilt


def test_run_migrations_is_idempotent(tmp_path):
    _use(tmp_path, "idem.db")
    from server.migrate import run_migrations

    run_migrations()
    rev1 = _head_rev()
    run_migrations()  # second run: managed -> upgrade head, no error
    assert _head_rev() == rev1
    assert "runs" in _tables()


def test_head_equals_models_no_pending_autogen(tmp_path):
    """The create_all == head invariant the boot adoption relies on: after
    migrating, ``alembic --autogenerate`` finds no table/column changes vs the
    models. If a model gains a column without the schema tracking it, this fails.
    """
    _use(tmp_path, "autogen.db")
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from server import models  # noqa: F401  (register on Base.metadata)
    from server.db import Base
    from server.migrate import run_migrations

    run_migrations()
    with db_mod.get_engine().connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    material = [d for d in diff if isinstance(d, tuple) and d and str(d[0]).startswith(
        ("add_table", "remove_table", "add_column", "remove_column"))]
    assert not material, "schema drift from the models: %r" % material


def test_delta_0003_adds_specs_extra_pack_ids(tmp_path):
    """A live DB stamped at 0002 (before multi-pack specs) gains the
    ``specs.extra_pack_ids_json`` column from the 0003 delta — the real upgrade
    path, distinct from a fresh DB where the baseline create_all already has it.
    Simulated by migrating to head, dropping the column and re-stamping at 0002."""
    _use(tmp_path, "delta0003.db")
    from alembic import command
    from alembic.config import Config

    from server.migrate import run_migrations

    run_migrations()

    def _spec_columns():
        # type: () -> set
        return {c["name"] for c in inspect(db_mod.get_engine()).get_columns("specs")}

    assert "extra_pack_ids_json" in _spec_columns()  # fresh DB: baseline has it

    # Rewind to the pre-0003 shape: drop the column, stamp at 0002.
    with db_mod.get_engine().begin() as conn:
        conn.execute(text("ALTER TABLE specs DROP COLUMN extra_pack_ids_json"))
        cfg = Config()
        cfg.set_main_option(
            "script_location",
            os.path.join(os.path.dirname(db_mod.__file__), "migrations"))
        cfg.attributes["connection"] = conn
        command.stamp(cfg, "0002_bigint_counters_and_indexes", purge=True)
    assert "extra_pack_ids_json" not in _spec_columns()

    run_migrations()  # managed at 0002 -> upgrade head applies 0003 (and on)
    assert _head_rev() == "0009_triggers"
    assert "extra_pack_ids_json" in _spec_columns()


def test_baseline_upgrade_builds_schema_via_cli(tmp_path):
    """A plain ``alembic upgrade head`` on an empty DB runs the baseline and
    creates the schema (the manual CLI path, distinct from run_migrations)."""
    url = _use(tmp_path, "cli.db")
    from alembic import command
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option(
        "script_location", os.path.join(os.path.dirname(db_mod.__file__), "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")  # env.py builds its own engine + runs the baseline
    assert {"runs", "api_tokens", "alembic_version"} <= _tables()


def test_delta_0004_adds_specs_eventgen_impl(tmp_path):
    """A live DB stamped at 0003 gains ``specs.eventgen_impl`` and
    ``specs.fast_envelope`` from the 0004 delta (the real upgrade path).
    Simulated by migrating to head, dropping both columns and re-stamping at
    0003."""
    _use(tmp_path, "delta0004.db")
    from alembic import command
    from alembic.config import Config

    from server.migrate import run_migrations

    run_migrations()

    def _spec_columns():
        # type: () -> set
        return {c["name"] for c in inspect(db_mod.get_engine()).get_columns("specs")}

    assert {"eventgen_impl", "fast_envelope"} <= _spec_columns()

    with db_mod.get_engine().begin() as conn:
        conn.execute(text("ALTER TABLE specs DROP COLUMN eventgen_impl"))
        conn.execute(text("ALTER TABLE specs DROP COLUMN fast_envelope"))
        cfg = Config()
        cfg.set_main_option(
            "script_location",
            os.path.join(os.path.dirname(db_mod.__file__), "migrations"))
        cfg.attributes["connection"] = conn
        command.stamp(cfg, "0003_spec_extra_pack_ids", purge=True)
    assert not ({"eventgen_impl", "fast_envelope"} & _spec_columns())

    run_migrations()  # managed at 0003 -> upgrade head applies 0004 (and on)
    assert _head_rev() == "0009_triggers"
    assert {"eventgen_impl", "fast_envelope"} <= _spec_columns()


def test_delta_0005_adds_specs_rate_shape(tmp_path):
    """A live DB stamped at 0004 gains ``specs.rate_shape`` from 0005."""
    _use(tmp_path, "delta0005.db")
    from alembic import command
    from alembic.config import Config

    from server.migrate import run_migrations

    run_migrations()

    def _spec_columns():
        # type: () -> set
        return {c["name"] for c in inspect(db_mod.get_engine()).get_columns("specs")}

    assert "rate_shape" in _spec_columns()
    with db_mod.get_engine().begin() as conn:
        conn.execute(text("ALTER TABLE specs DROP COLUMN rate_shape"))
        cfg = Config()
        cfg.set_main_option(
            "script_location",
            os.path.join(os.path.dirname(db_mod.__file__), "migrations"))
        cfg.attributes["connection"] = conn
        command.stamp(cfg, "0004_spec_eventgen_impl", purge=True)
    assert "rate_shape" not in _spec_columns()
    run_migrations()
    assert _head_rev() == "0009_triggers"
    assert "rate_shape" in _spec_columns()


def test_delta_0006_adds_pseudonym_keys_and_never_drops_it(tmp_path):
    """0006 creates ``pseudonym_keys``; its downgrade deliberately keeps it.

    The row is the only copy of the mapping between an operator's real
    identifiers and the stand-ins already written into their packs, so a
    rollback that removed it would destroy correlation between packs built
    before and after, permanently.
    """
    _use(tmp_path, "delta0006.db")
    from alembic import command
    from alembic.config import Config

    from server.migrate import run_migrations
    from server.models import PseudonymKey

    run_migrations()

    def _tables():
        # type: () -> set
        return set(inspect(db_mod.get_engine()).get_table_names())

    def _cfg(conn):
        cfg = Config()
        cfg.set_main_option(
            "script_location",
            os.path.join(os.path.dirname(db_mod.__file__), "migrations"))
        cfg.attributes["connection"] = conn
        return cfg

    assert "pseudonym_keys" in _tables()
    cols = {c["name"] for c in inspect(db_mod.get_engine()).get_columns("pseudonym_keys")}
    assert {"id", "name", "key_encrypted", "fingerprint", "algorithm",
            "created_at", "created_by"} <= cols

    # A database stamped back at 0005 without the table is repaired by 0006.
    with db_mod.get_engine().begin() as conn:
        PseudonymKey.__table__.drop(conn)
        command.stamp(_cfg(conn), "0005_spec_rate_shape", purge=True)
    assert "pseudonym_keys" not in _tables()
    run_migrations()
    assert _head_rev() == "0009_triggers"
    assert "pseudonym_keys" in _tables()

    # And the downgrade is a no-op: the table survives it.
    with db_mod.get_engine().begin() as conn:
        command.downgrade(_cfg(conn), "0005_spec_rate_shape")
    assert "pseudonym_keys" in _tables(), "the key table must survive a rollback"


def test_delta_0009_adds_triggers_and_their_history(tmp_path):
    """0009 creates ``triggers`` and ``trigger_fires`` on a database that
    predates them, in the shape the models expect.

    A fresh database gets both from the baseline (it builds from the models),
    so the delta is only really exercised on an existing one: drop the tables,
    stamp back to 0008 and let 0009 build them from its own DDL.
    """
    _use(tmp_path, "delta0009.db")
    from alembic import command
    from alembic.autogenerate import compare_metadata
    from alembic.config import Config
    from alembic.migration import MigrationContext

    from server.db import Base
    from server.migrate import run_migrations
    from server.models import Trigger, TriggerFire

    def _cfg(conn):
        cfg = Config()
        cfg.set_main_option(
            "script_location",
            os.path.join(os.path.dirname(db_mod.__file__), "migrations"))
        cfg.attributes["connection"] = conn
        return cfg

    run_migrations()
    assert {"triggers", "trigger_fires"} <= _tables()

    with db_mod.get_engine().begin() as conn:
        TriggerFire.__table__.drop(conn)
        Trigger.__table__.drop(conn)
        command.stamp(_cfg(conn), "0008_run_pause", purge=True)
    assert not {"triggers", "trigger_fires"} & _tables()

    run_migrations()
    assert _head_rev() == "0009_triggers"
    assert {"triggers", "trigger_fires"} <= _tables()

    # What 0009 built is what the models describe: no table or column either
    # side lacks, the two unique names, and the history index.
    with db_mod.get_engine().connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    material = [d for d in diff if isinstance(d, tuple) and d and str(d[0]).startswith(
        ("add_table", "remove_table", "add_column", "remove_column"))]
    assert not material, "0009 and the models disagree: %r" % material
    insp = inspect(db_mod.get_engine())
    assert [u["column_names"] for u in insp.get_unique_constraints("triggers")] == [["name"]]
    assert [u["column_names"] for u in insp.get_unique_constraints("trigger_fires")] == [
        ["fire_id"]]
    assert [(i["name"], i["column_names"]) for i in insp.get_indexes("trigger_fires")] == [
        ("ix_trigger_fires_trigger_fired", ["trigger_id", "fired_at"])]

    # The rebuilt tables take rows, with the foreign keys the model declares.
    from server.models import Target

    session = db_mod.SessionLocal()
    try:
        target = Target(name="t", hec_url="http://127.0.0.1:1")
        session.add(target)
        session.flush()
        trigger = Trigger(name="brute", target_id=target.id, events_text="x")
        session.add(trigger)
        session.flush()
        session.add(TriggerFire(trigger_id=trigger.id, fire_id="f1", status="ok",
                                events_total=1, events_sent=1, bytes_sent=1))
        session.commit()
        assert session.execute(text("select count(*) from trigger_fires")).scalar() == 1
    finally:
        session.close()

    # And the downgrade takes both away again.
    with db_mod.get_engine().begin() as conn:
        command.downgrade(_cfg(conn), "0008_run_pause")
    assert not {"triggers", "trigger_fires"} & _tables()
