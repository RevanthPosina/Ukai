from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.bench.synthetic import make_trips


def test_explain_with_params():
    b = DuckDBBackend()
    b.load_table("trips", make_trips(1000))
    p = b.explain("SELECT count(*) AS n FROM trips WHERE city = ?", params=["nyc"])
    assert [n.table for n in p.scan_nodes] == ["trips"]
    assert p.output_columns == ("n",)
    b.close()
