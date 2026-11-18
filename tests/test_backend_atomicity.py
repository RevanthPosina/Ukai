import threading

from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.bench.synthetic import make_trips


def _count(b: DuckDBBackend) -> int:
    return b.execute("r", "SELECT count(*) AS n FROM trips").table.column("n")[0].as_py()


def test_snapshot_token_always_matches_data_seen():
    b = DuckDBBackend()
    b.load_table("trips", make_trips(100))
    b.open_session("r")
    done = threading.Event()
    errors: list[BaseException] = []

    def writer():
        try:
            for i in range(50):
                b.append("trips", make_trips(1, start_id=1000 + i))
        except BaseException as e:  # noqa: BLE001
            errors.append(e)
        finally:
            done.set()

    seen: dict[str, int] = {}
    stable = 0
    t = threading.Thread(target=writer)
    t.start()
    extra = 5  # extra rounds after the writer stops guarantee some stable samples
    while extra:
        extra -= done.is_set()
        s1 = b.snapshot_id("trips")
        n = _count(b)
        s2 = b.snapshot_id("trips")
        if s1 == s2:
            stable += 1
            assert seen.setdefault(s1, n) == n
    t.join()
    assert not errors
    n = _count(b)
    assert n == 150 and seen.get(b.snapshot_id("trips"), n) == n
    assert stable > 0
    b.close()
