"""What a run leaves in PostgreSQL, the run queue, and clip immutability."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from tests.support.contract import ContractClient
from tests.support.fakes import SPOKEN, VIDEO, submit, wait_for
from tests.support.seed import seed
from yolt import ingest, word_blocks
from yolt.db import SCHEMA_VERSION, Database, DatabaseUnavailable, RunCancelled, SchemaMismatch, create_schema
from yolt.repo import episodes
from yolt.server import create_app

HOOK = "A strong hook in the first 3 seconds."


def rows(database_url: str, sql: str, *params) -> list[dict]:
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


def test_a_run_stores_words_clips_quotes_and_passages(client, fake, database_url):
    client.put("/api/v1/settings", json={"llm_api_key": "sk-secret"})
    run_id = submit(client)
    wait_for(client, run_id, "ready")

    [tv] = rows(database_url, "SELECT * FROM transcript_versions")
    [block] = rows(database_url, "SELECT first_seq, last_seq FROM transcript_word_blocks")
    assert block == {"first_seq": 1, "last_seq": 14}
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        words = episodes.words(conn, tv["id"], 1, 14)
    assert tv["source"] == "parakeet" and tv["language"] == "en" and tv["duration_ms"] == 20000
    assert [w["seq"] for w in words] == list(range(1, 15)) and tv["word_count"] == 14
    assert tv["full_text"] == SPOKEN == " ".join(w["word"] for w in words)

    first, second = rows(database_url, "SELECT * FROM clips ORDER BY rank")
    assert (first["title"], first["summary"], first["local_clip_id"]) == ("The Thing", "d1", "clip_001")
    assert (first["start_ms"], first["end_ms"], first["first_word_seq"], first["last_word_seq"]) == (0, 4850, 1, 4)
    assert (second["title"], second["first_word_seq"], second["last_word_seq"]) == ("Second", 5, 9)
    assert first["details"]["category"] == {"primary": "insight"}

    [quote] = rows(database_url, "SELECT * FROM clip_quotes")
    assert (quote["clip_id"], quote["quote_text"], quote["first_word_seq"], quote["last_word_seq"]) == (
        first["id"], "here's the thing", 2, 4)
    passages = rows(database_url, "SELECT * FROM passages ORDER BY clip_id")
    assert [(p["clip_id"], p["first_word_seq"], p["last_word_seq"], p["text"]) for p in passages] == [
        (first["id"], 1, 4, "So here's the thing."),
        (second["id"], 5, 9, "Nobody saw it coming, honestly."),
    ]

    [run] = rows(database_url, "SELECT * FROM runs")
    assert run["transcript_version_id"] == tv["id"] and run["attempts"] == 1 and run["finished_at"]
    assert run["params"]["min_clip_duration_seconds"] == "20" and "llm_api_key" not in run["params"]
    [episode] = rows(database_url, "SELECT e.*, p.name, p.url FROM episodes e JOIN podcasts p ON p.id = e.podcast_id")
    assert (episode["video_id"], episode["title"], episode["duration_ms"]) == (VIDEO, "Great Episode", 20000)
    assert (episode["name"], episode["url"]) == ("Some Pod", "https://www.youtube.com/@pod")


def test_reclipping_reuses_the_transcript_and_keeps_earlier_clips(client, fake, database_url):
    wait_for(client, submit(client), "ready")
    before = rows(database_url, "SELECT id, slug, run_id, first_word_seq FROM clips ORDER BY id")
    wait_for(client, submit(client, instructions=HOOK), "ready")

    after = rows(database_url, "SELECT id, slug, run_id, first_word_seq FROM clips ORDER BY id")
    assert after[:2] == before and len(after) == 4
    assert len(rows(database_url, "SELECT id FROM transcript_versions")) == 1
    assert len({r["transcript_version_id"] for r in rows(database_url, "SELECT * FROM runs")}) == 1
    assert fake.transcribe_calls == 1


def test_word_blocks_read_back_exactly_and_bound_compilation_items(database_url):
    """Words round-trip across a block boundary (odd timings, multi-word tokens), and a compilation item's
    boundary words must exist: their block by foreign key, the word within it by trigger."""
    words = [ingest.Word(seq, "two words 🦜" if seq == 256 else str(seq),
                         2 if seq == 257 else seq * 100,
                         2**33 if seq == 258 else seq * 100 + 40)
             for seq in range(1, 260)]
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        episode = conn.execute("""
            INSERT INTO episodes (platform, video_id, source_url) VALUES ('youtube', 'blocks', 'https://example.test')
            RETURNING id
        """).fetchone()["id"]
        version = conn.execute("""
            INSERT INTO transcript_versions (episode_id, source, timing_digest, word_count, full_text, punctuated)
            VALUES (%s, 'parakeet', %s, %s, %s, false) RETURNING id
        """, (episode, ingest.timing_digest(words), len(words), ingest.full_text(words))).fetchone()["id"]
        word_blocks.save(conn, version, words)
        run = conn.execute("""
            INSERT INTO runs (episode_id, transcript_version_id) VALUES (%s, %s) RETURNING id
        """, (episode, version)).fetchone()["id"]
        clip = conn.execute("""
            INSERT INTO clips (slug, run_id, rank, title, start_ms, end_ms, first_word_seq, last_word_seq)
            VALUES ('blocks', %s, 1, 'Blocks', 1, 50000, 1, 259) RETURNING id
        """, (run,)).fetchone()["id"]
        revision = conn.execute("INSERT INTO compilations (title, revision) VALUES ('Blocks', 1) RETURNING id").fetchone()["id"]
        conn.execute("""
            INSERT INTO compilation_items
            (compilation_id, position, clip_id, transcript_version_id, first_word_seq, last_word_seq, start_ms, end_ms)
            VALUES (%s, 1, %s, %s, 256, 259, 10, 50000)
        """, (revision, clip, version))
        assert word_blocks.read_all(conn, version) == words
        assert word_blocks.read_all(conn, version, before_ms=3) == [words[256]]
        assert word_blocks.read_ranges(conn, [(version, 255, 259), (version, 256, 257), (version, 260, 300)]) == [
            words[254:], words[255:257], [],
        ]
        for past_the_end in (260, 600):  # within the last block (the trigger); in no block (the foreign key)
            with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
                conn.execute("UPDATE compilation_items SET last_word_seq = %s", (past_the_end,))


META = {"title": "Great Episode", "channel": "Some Pod", "duration_seconds": 20}


def make_ready_run(db: Database) -> dict:
    run = db.run(db.submit(VIDEO, "", META))
    words = ingest.word_rows([{"text": "Hello", "start_seconds": 0, "end_seconds": 0.5},
                              {"text": "there.", "start_seconds": 0.6, "end_seconds": 1.0}])
    version = db.save_transcript(run["episode_id"], words, source="youtube", model=None, language="en",
                                 duration_ms=None)
    assert db.save_transcript(run["episode_id"], words, source="youtube", model=None, language="en",
                              duration_ms=None) == version  # same words: same version
    db.update_run(run["id"], transcript_version_id=version)
    db.finish_run(run["id"], ingest.build_clips({"clips": [{"start_seconds": 0, "end_seconds": 1}]}, words))
    return db.run(run["id"])


def test_a_cancelled_run_is_never_resumed_finished_or_failed(database_url):
    db = Database(database_url)
    try:
        run_id = db.submit(VIDEO, "", META)
        assert db.claim_next_run() == run_id
        db.set_stage(run_id, "fetching")
        assert db.cancel_run(run_id) and not db.cancel_run(run_id)
        words = ingest.word_rows([{"text": "Hello.", "start_seconds": 0, "end_seconds": 1}])
        clips = ingest.build_clips({"clips": [{"start_seconds": 0, "end_seconds": 1}]}, words)
        for write in (lambda: db.set_stage(run_id, "identifying"), lambda: db.set_step(run_id, "saving"),
                      lambda: db.update_run(run_id, progress=0.5), lambda: db.ensure_processing(run_id),
                      lambda: db.finish_run(run_id, clips)):
            with pytest.raises(RunCancelled):
                write()
        db.fail_run(run_id, "boom")  # e.g. a service error landing just after the cancel
        run = db.run(run_id)
        assert run["status"] == "cancelled" and run["stage"] == "fetching"
        assert run["error"] is None and run["clip_count"] == 0
        assert db.requeue_interrupted() == 0 and db.claim_next_run() is None
    finally:
        db.close()


def test_clips_are_never_replaced(database_url):
    db = Database(database_url)
    try:
        run = make_ready_run(db)
        assert run["status"] == "ready" and run["clip_count"] == 1
        with pytest.raises(RuntimeError, match="never replaced"):
            db.finish_run(run["id"], [])
        assert db.run(run["id"])["clip_count"] == 1
    finally:
        db.close()


def test_queue_claims_oldest_first_and_requeues_interrupted_runs(database_url):
    db = Database(database_url)
    try:
        a = db.submit("aaaaaaaaaaa", "", META)
        b = db.submit("bbbbbbbbbbb", "", META)
        assert [db.claim_next_run(), db.claim_next_run(), db.claim_next_run()] == [a, b, None]
        assert db.run(a)["status"] == "processing"
        assert db.requeue_interrupted() == 2
        assert db.claim_next_run() == a
    finally:
        db.close()


def test_concurrent_submissions_of_the_same_link_make_one_episode_and_a_run_each(database_url):
    db = Database(database_url)
    barrier = threading.Barrier(6)

    def go(_):
        barrier.wait()
        return db.submit(VIDEO, HOOK, META)

    try:
        with ThreadPoolExecutor(6) as pool:
            run_ids = list(pool.map(go, range(6)))
        assert len(set(run_ids)) == 6
        assert len({db.run(run_id)["episode_id"] for run_id in run_ids}) == 1
    finally:
        db.close()


def test_restart_resumes_an_interrupted_run(fake, tmp_path, database_url):
    db = Database(database_url)
    run_id = db.submit(VIDEO, "", META)
    assert db.claim_next_run() == run_id  # the server died mid-run
    db.close()

    app = create_app(tmp_path, database_url=database_url, allowed_hosts=["testserver"], poll_seconds=0,
                     client_factory=lambda: httpx.Client(transport=httpx.MockTransport(fake.handler)))
    with TestClient(app) as client:
        assert wait_for(ContractClient(client), run_id, "ready")["clip_count"] == 2


def test_the_schema_is_created_in_an_empty_database_once(pg, database_url):
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        assert create_schema(conn) is False  # already there: left as it is
    with psycopg.connect(pg.create("schema_empty"), row_factory=dict_row) as conn:
        assert create_schema(conn) is True
        assert conn.execute("SELECT version FROM schema_version").fetchone() == {"version": SCHEMA_VERSION}


@pytest.mark.parametrize("made_by", ["older_yolt", "other_version"])
def test_a_database_made_by_another_schema_is_refused_untouched(pg, made_by):
    url = pg.create(f"schema_{made_by}")
    with psycopg.connect(url, row_factory=dict_row) as conn:
        if made_by == "older_yolt":  # numbered migrations, and no schema_version
            conn.execute("CREATE TABLE schema_migrations (version integer PRIMARY KEY)")
        else:
            create_schema(conn)
            conn.execute("UPDATE schema_version SET version = version + 1")
        conn.commit()
    with pytest.raises(SchemaMismatch, match="make db-reset"):
        Database(url)
    with psycopg.connect(url, row_factory=dict_row) as conn:
        made = conn.execute("SELECT to_regclass('clips') IS NOT NULL AS clips, "
                            "to_regclass('schema_migrations') IS NOT NULL AS old").fetchone()
        assert made == ({"clips": False, "old": True} if made_by == "older_yolt" else {"clips": True, "old": False})


def test_vectors_are_halfvecs_kept_in_their_rows(database_url):
    """A halfvec(1024) row is just over the ~2 KB TOAST threshold; STORAGE MAIN keeps the vector in its row, and
    the lookup indexes hold the other columns, so counting what's embedded never reads the rows."""
    import random

    db = Database(database_url)
    try:
        seed(db, "aaaaaaaaaaa")
    finally:
        db.close()
    rng = random.Random(7)  # dense values, which don't compress (a sparse vector would stay in its row anyway)
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        clip_id = conn.execute("SELECT min(id) AS id FROM clips").fetchone()["id"]
        stored = [round(rng.uniform(-1, 1), 6) for _ in range(1024)]
        conn.execute("INSERT INTO clip_vectors (clip_id, model_name, embedding) VALUES (%s, 'm@1024', %s::real[]::halfvec)",
                     (clip_id, stored))
        toast = conn.execute("SELECT reltoastrelid::regclass::text AS t FROM pg_class "
                             "WHERE oid = 'clip_vectors'::regclass").fetchone()["t"]
        assert conn.execute(f"SELECT count(*) AS n FROM {toast}").fetchone()["n"] == 0
        assert conn.execute("SELECT attrelid::regclass::text AS t, format_type(atttypid, atttypmod) AS type, attstorage "
                            "FROM pg_attribute WHERE attname = 'embedding' AND attrelid IN "
                            "('clip_vectors'::regclass, 'passage_vectors'::regclass) ORDER BY 1").fetchall() == [
            {"t": "clip_vectors", "type": "halfvec(1024)", "attstorage": "m"},
            {"t": "passage_vectors", "type": "halfvec(1024)", "attstorage": "m"}]
        # 16-bit floats: within a step (2^-11 below 1) of what was stored.
        assert conn.execute("SELECT embedding::real[] AS v FROM clip_vectors").fetchone()["v"] == pytest.approx(
            stored, abs=2 ** -11)
        assert {r["indexname"] for r in conn.execute("SELECT indexname FROM pg_indexes WHERE tablename IN "
                                                     "('clip_vectors', 'passage_vectors')")} >= {
            "clip_vectors_lookup_idx", "passage_vectors_lookup_idx"}


def test_unreachable_database_error_hides_the_password():
    with pytest.raises(DatabaseUnavailable) as error:
        Database("postgresql://yolt:hunter2@127.0.0.1:1/yolt", wait_seconds=0.5)
    assert "hunter2" not in str(error.value) and "yolt:***@127.0.0.1:1/yolt" in str(error.value)


def vector_counts(database_url: str) -> tuple[int, int]:
    [row] = rows(database_url, "SELECT (SELECT count(*) FROM clip_vectors) AS c, (SELECT count(*) FROM passage_vectors) AS p")
    return row["c"], row["p"]


def test_a_ready_run_is_embedded(client, fake, database_url):
    assert client.put("/api/v1/settings", json={"embed_url": "http://embeddings.example/v1/embeddings"}).status_code == 200
    wait_for(client, submit(client), "ready")
    deadline = time.time() + 5
    while vector_counts(database_url) != (2, 2) and time.time() < deadline:
        time.sleep(0.05)
    assert vector_counts(database_url) == (2, 2)
    [model] = {r["model_name"] for r in rows(database_url, "SELECT model_name FROM clip_vectors")}
    assert model == "Qwen/Qwen3-Embedding-8B@1024"
    texts = [t for batch in fake.embeddings.calls for t in batch]
    assert "The Thing\nd1\nhere's the thing" in texts and "So here's the thing." in texts


def test_an_embedding_outage_never_fails_a_run_and_is_caught_up(client, fake, database_url):
    assert client.put("/api/v1/settings", json={"embed_url": "http://embeddings.example/v1/embeddings"}).status_code == 200
    fake.embeddings.down = True
    run = wait_for(client, submit(client), "ready")
    assert run["clip_count"] == 2 and vector_counts(database_url) == (0, 0)

    fake.embeddings.down = False
    worker = client.app.state.worker
    worker._backfill_after = 0  # skip the retry delay
    worker.wake()
    deadline = time.time() + 5
    while vector_counts(database_url) != (2, 2) and time.time() < deadline:
        time.sleep(0.05)
    assert vector_counts(database_url) == (2, 2)


def test_fixing_the_embedding_settings_catches_up_without_waiting(client, fake, database_url):
    assert client.put("/api/v1/settings", json={"embed_url": "http://embeddings.example/v1/embeddings"}).status_code == 200
    fake.embeddings.down = True
    wait_for(client, submit(client), "ready")
    assert client.app.state.worker._backfill_after > time.monotonic()  # backing off after the failure
    fake.embeddings.down = False
    client.put("/api/v1/settings", json={"embed_url": "http://127.0.0.1:8098/v1/embeddings"})
    deadline = time.time() + 5
    while vector_counts(database_url) != (2, 2) and time.time() < deadline:
        time.sleep(0.05)
    assert vector_counts(database_url) == (2, 2)
