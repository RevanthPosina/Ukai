import pytest

from ukaidb.engine.errors import UkaiError
from ukaidb.engine.fingerprint import fingerprint
from ukaidb.engine.safety import check_safe

SAME = [
    (
        "SELECT city, sum(fare) FROM trips WHERE day > 3 AND city IN ('sf','nyc') GROUP BY city",
        "select CITY,  SUM(fare)\n from TRIPS where city in ('nyc', 'sf') and day>3 group by city",
    ),
    (
        "SELECT t.city FROM trips t WHERE t.fare > 10",
        "SELECT x.city FROM trips AS x WHERE x.fare > 10",
    ),
    ("SELECT * FROM trips WHERE a = 1 OR b = 2", "SELECT * FROM trips WHERE b = 2 OR a = 1"),
]

DIFFERENT = [
    ("SELECT * FROM trips WHERE city = 'nyc'", "SELECT * FROM trips WHERE city = 'NYC'"),
    ("SELECT fare FROM trips LIMIT 5", "SELECT fare FROM trips LIMIT 6"),
    ("SELECT fare - miles FROM trips", "SELECT miles - fare FROM trips"),  # not commutative
    ("SELECT id AS k FROM trips", "SELECT id FROM trips"),  # output aliases are kept
    # alias swap + ORDER BY alias must never collide with the plain query
    (
        "SELECT fare AS miles, miles AS fare FROM trips ORDER BY fare",
        "SELECT fare, miles FROM trips ORDER BY fare",
    ),
]


@pytest.mark.parametrize("a,b", SAME)
def test_equivalent_queries_share_exact(a, b):
    assert fingerprint(a).exact == fingerprint(b).exact


@pytest.mark.parametrize("a,b", DIFFERENT)
def test_different_queries_differ(a, b):
    assert fingerprint(a).exact != fingerprint(b).exact


def test_shape_ignores_literals():
    a = fingerprint("SELECT * FROM trips WHERE city = 'nyc' AND day < 5 LIMIT 10")
    b = fingerprint("SELECT * FROM trips WHERE city = 'sf' AND day < 9 LIMIT 3")
    assert a.exact != b.exact and a.shape == b.shape
    c = fingerprint("SELECT * FROM trips WHERE city IN ('a') ")
    d = fingerprint("SELECT * FROM trips WHERE city IN ('a', 'b', 'c')")
    assert c.shape == d.shape


def test_params_are_part_of_exact():
    q = "SELECT count(*) FROM trips WHERE city = ?"
    assert fingerprint(q, ["nyc"]).exact != fingerprint(q, ["sf"]).exact
    assert fingerprint(q, ["nyc"]).shape == fingerprint(q, ["sf"]).shape


def test_shadowed_alias_is_not_misnormalized():
    # alias t reused in two scopes: inner t.id means big in A, but outer trips in B
    a = "SELECT (SELECT max(t.id) FROM big t) AS m FROM trips t"
    b = "SELECT (SELECT max(t.id) FROM big u) AS m FROM trips t"
    assert fingerprint(a).exact != fingerprint(b).exact
    # unique aliases in nested scopes still normalize
    c = "SELECT (SELECT max(u.x) FROM big u) AS m FROM trips t WHERE t.day = 1"
    d = "SELECT (SELECT max(q.x) FROM big q) AS m FROM trips p WHERE p.day = 1"
    assert fingerprint(c).exact == fingerprint(d).exact


def test_tables_exclude_ctes():
    fp = fingerprint("WITH c AS (SELECT * FROM trips) SELECT * FROM c JOIN big ON c.id = big.x")
    assert fp.tables == frozenset({"trips", "big"})


@pytest.mark.parametrize(
    "q",
    [
        "SELECT random()",
        "SELECT now()",
        "SELECT current_date",
        "SELECT * FROM trips USING SAMPLE 10",
        "SELECT gen_random_uuid()",
    ],
)
def test_nondeterministic_not_cacheable(q):
    assert fingerprint(q).cacheable is False


def test_deterministic_cacheable():
    assert fingerprint("SELECT count(*) FROM trips").cacheable is True


@pytest.mark.parametrize(
    "q",
    [
        "INSERT INTO trips VALUES (1)",
        "DROP TABLE trips",
        "COPY trips TO 'x.csv'",
        "ATTACH 'x.db'",
        "PRAGMA version",
        "SET threads = 1",
        "INSTALL httpfs",
        "SELECT 1; DROP TABLE trips",
        "SELECT * FROM read_csv('/etc/passwd')",
        "SELECT * FROM read_parquet('x.parquet')",
        "SELECT * FROM '/etc/passwd'",
        "SELECT * FROM glob('*')",
        "SELECT getenv('HOME')",
        "SELECT * FROM pool_abc.trips",
        "SELECT * FROM __ukai_snapshots",
    ],
)
def test_forbidden(q):
    with pytest.raises(UkaiError) as ei:
        check_safe(q)
    assert ei.value.code == "forbidden_statement"


@pytest.mark.parametrize(
    "q",
    [
        "SELECT * FROM trips",
        "WITH a AS (SELECT 1 AS x) SELECT * FROM a",
        "SELECT * FROM range(10)",
        "SELECT unnest([1,2])",
    ],
)
def test_allowed(q):
    check_safe(q)


def test_output_name_casing_is_preserved():
    # DuckDB names unaliased expressions from their text: sum(FARE) vs sum(fare).
    assert (
        fingerprint("SELECT sum(FARE) FROM trips").exact
        != fingerprint("SELECT sum(fare) FROM trips").exact
    )
    # plain column refs take the catalog name, so casing there is still normalized
    assert (
        fingerprint("SELECT CITY FROM trips").exact == fingerprint("SELECT city FROM trips").exact
    )
    assert (
        fingerprint("SELECT sum(FARE) AS f FROM trips").exact
        == fingerprint("SELECT sum(fare) AS f FROM trips").exact
    )
