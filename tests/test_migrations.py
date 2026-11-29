from sqlalchemy import create_engine, text

from setuhaul.cli import downgrade, migrate, recreate_database


def _objects(engine):
    with engine.connect() as c:
        rels = c.execute(text(
            "SELECT relname FROM pg_class JOIN pg_namespace n ON n.oid = relnamespace "
            "WHERE n.nspname = 'public' AND relkind IN ('r','v','m','S','i') "
            "AND relname NOT LIKE 'alembic_version%'"
        )).scalars().all()
        funcs = c.execute(text(
            "SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'public'"
        )).scalars().all()
        exts = c.execute(text("SELECT extname FROM pg_extension WHERE extname = 'btree_gist'")).scalars().all()
    return sorted(rels), sorted(funcs), exts


def test_up_down_up_on_empty_db(scratch_db):
    url = scratch_db("setuhaul_migration_test")
    recreate_database(url)
    engine = create_engine(url)
    try:
        migrate(url)
        rels1, funcs1, _ = _objects(engine)
        assert "capacity_claims" in rels1 and "v_latest_eta" in rels1 and "forbid_mutation" in funcs1

        downgrade(url, "base")
        rels, funcs, exts = _objects(engine)
        assert rels == [] and funcs == [] and exts == []

        migrate(url)
        rels2, funcs2, _ = _objects(engine)
        assert (rels2, funcs2) == (rels1, funcs1)
    finally:
        engine.dispose()
