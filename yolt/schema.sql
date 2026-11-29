-- Yolt's database: videos, transcripts, clipping runs and the clips they produce, plus subscriptions and settings.
--
-- Created when Yolt first starts on an empty database (yolt/db.py, create_schema). There are no migrations:
-- change this file, bump SCHEMA_VERSION in yolt/db.py, and reset the database (`make db-reset`). Yolt refuses
-- to start on a database made by another version.
--
-- An episode is a video. A run is one clipping job on it (a video + instructions); re-clipping makes a new
-- run and reuses the transcript. Clips are immutable once their run is ready: compilations reference them.
-- Times are integer milliseconds in the original video; word ranges are inclusive.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE schema_version (
    id boolean PRIMARY KEY DEFAULT TRUE CHECK (id),  -- one row
    version integer NOT NULL
);

CREATE TABLE settings (
    key text PRIMARY KEY,
    value text NOT NULL
);

-- A YouTube channel. Subscribing creates one if no episode has yet.
CREATE TABLE podcasts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    platform text NOT NULL,
    external_id text NOT NULL,  -- channel id, else channel URL, else name
    name text NOT NULL,
    url text,
    UNIQUE (platform, external_id)
);

CREATE TABLE episodes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    platform text NOT NULL,
    video_id text NOT NULL,
    source_url text NOT NULL,
    podcast_id bigint REFERENCES podcasts (id),
    -- Filled in when the first run fetches the video's details.
    title text,
    published_at timestamptz,
    duration_ms bigint CHECK (duration_ms > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    -- Speaker inference's input that isn't stored elsewhere, and whether inference has run (finding nobody is
    -- a result too). Null means pending: the worker tries again when it's idle. Retries rotate through
    -- episodes (speakers_tried_at) instead of retrying the same one, and an episode whose answers keep coming
    -- back unusable is given up on (its speakers can still be set by hand). LLM outages aren't attempts.
    description text,
    speakers_inferred_at timestamptz,
    speakers_attempts integer NOT NULL DEFAULT 0,
    speakers_tried_at timestamptz,
    UNIQUE (platform, video_id)
);
CREATE INDEX episodes_published_idx ON episodes (published_at DESC NULLS LAST, id DESC);

-- One word-timed transcript of an episode. Every word is kept (transcript_word_blocks).
CREATE TABLE transcript_versions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    episode_id bigint NOT NULL REFERENCES episodes (id),
    source text NOT NULL CHECK (source IN ('parakeet', 'youtube', 'youtube_auto')),
    model text,
    language text,
    timing_digest text NOT NULL,
    word_count integer NOT NULL CHECK (word_count > 0),
    duration_ms bigint CHECK (duration_ms > 0),
    full_text text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    -- Whether it has sentence punctuation. YouTube's auto-captions don't, and the checks that read sentence
    -- ends (starts/ends mid-sentence, follows a question) would give wrong answers on them, so they're skipped
    -- for unpunctuated transcripts. The rule: at least 1 sentence end per 100 words (ingest.punctuated).
    punctuated boolean NOT NULL,
    -- Keyword search over whole transcripts (GET /episodes?q=) ranks matches with ts_rank_cd, which needs the
    -- tsvector itself; an expression index finds matches but can't hand it back. Stored, it's tokenized once.
    fts tsvector GENERATED ALWAYS AS (to_tsvector('english', full_text)) STORED,
    UNIQUE (episode_id, timing_digest)
);
CREATE INDEX transcript_versions_episode_idx ON transcript_versions (episode_id, id DESC);
CREATE INDEX transcript_versions_fts_idx ON transcript_versions USING gin (fts);

-- A transcript's words, 256 to a block (yolt/word_blocks.py, BLOCK_SIZE): each block independently readable,
-- its start deltas, end corrections and exact tokens zlib-compressed. min_start_ms finds a transcript's opening.
CREATE TABLE transcript_word_blocks (
    transcript_version_id bigint NOT NULL REFERENCES transcript_versions (id),
    first_seq integer NOT NULL CHECK (first_seq > 0 AND (first_seq - 1) % 256 = 0),
    last_seq integer NOT NULL CHECK (last_seq >= first_seq AND last_seq - first_seq < 256),
    start_ms bigint NOT NULL CHECK (start_ms >= 0),
    min_start_ms bigint NOT NULL CHECK (min_start_ms BETWEEN 0 AND start_ms),
    payload bytea NOT NULL,
    PRIMARY KEY (transcript_version_id, first_seq)
);

-- A clipping job, and the queue: the worker claims the oldest queued run. A video can be clipped any number
-- of times, with the same focus and clip options or not: each POST /runs queues a new run.
CREATE TABLE runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    episode_id bigint NOT NULL REFERENCES episodes (id),
    instructions text NOT NULL DEFAULT '',  -- Highlightr "style"; '' is Highlightr's default
    transcript_version_id bigint REFERENCES transcript_versions (id),
    -- A queued or processing run can be cancelled. It keeps the stage it stopped at, like a failed run, and
    -- retrying it queues it again.
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'processing', 'ready', 'failed', 'cancelled')),
    stage text CHECK (stage IN ('fetching', 'captions', 'downloading', 'transcribing', 'identifying')),
    stage_started_at timestamptz,
    progress double precision,
    detail text,
    error text,
    attempts integer NOT NULL DEFAULT 0,
    params jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(params) = 'object'),  -- what Highlightr was sent, minus secrets
    created_at timestamptz NOT NULL DEFAULT now(),
    queued_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    -- The step within a stage made of several: while identifying, which of Highlightr's steps the job is on
    -- (waiting, discovering, ranking, writing headlines), then Yolt saving the clips.
    step text,
    step_started_at timestamptz,
    -- How many times Yolt stopped unexpectedly (a crash, a kill, running out of memory) while working on the
    -- run since Retry last queued it. A clean shutdown requeues its run and doesn't count. A run that keeps
    -- taking the server down fails after MAX_INTERRUPTIONS instead of being retried on every start.
    interruptions integer NOT NULL DEFAULT 0,
    -- The run's own clip options (POST /runs `options`: min_clip_seconds, max_clip_seconds, max_clips,
    -- candidates_per_window), each overriding its setting for this run; '{}' follows Settings.
    options jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(options) = 'object')
);
CREATE INDEX runs_queue_idx ON runs (queued_at, id) WHERE status = 'queued';
CREATE INDEX runs_created_idx ON runs (created_at DESC, id DESC);
CREATE INDEX runs_episode_idx ON runs (episode_id, id);

CREATE TABLE clips (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    slug text NOT NULL UNIQUE,  -- unguessable share id: /c/<slug>
    run_id bigint NOT NULL REFERENCES runs (id),
    local_clip_id text,         -- Highlightr's clip_id
    rank integer NOT NULL,
    title text NOT NULL,
    summary text,
    start_ms bigint NOT NULL,
    end_ms bigint NOT NULL,
    first_word_seq integer NOT NULL,
    last_word_seq integer NOT NULL,
    overall_score double precision,
    details jsonb NOT NULL DEFAULT '{}',  -- the raw Highlightr clip, minus best_description (that's summary)
    has_thumb boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (start_ms >= 0 AND start_ms < end_ms AND first_word_seq <= last_word_seq)
);
CREATE INDEX clips_run_idx ON clips (run_id, rank);
CREATE INDEX clips_created_idx ON clips (created_at DESC, run_id, rank);

CREATE TABLE clip_quotes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    clip_id bigint NOT NULL REFERENCES clips (id),
    ordinal integer NOT NULL CHECK (ordinal > 0),
    quote_text text NOT NULL,
    first_word_seq integer,  -- null when the quote isn't found verbatim in the clip
    last_word_seq integer,
    UNIQUE (clip_id, ordinal)
);

-- ~20-second chunks of each clip, for keyword and semantic search.
CREATE TABLE passages (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    clip_id bigint NOT NULL REFERENCES clips (id),
    segmentation_version text NOT NULL,
    first_word_seq integer NOT NULL,
    last_word_seq integer NOT NULL,
    text text NOT NULL,
    -- Keyword search over clips (GET /clips?q=, hybrid search, the TV's topic, facets) ranks the matching
    -- passages with ts_rank_cd, which needs the tsvector itself: stored, so a search doesn't re-tokenize them.
    fts tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
    UNIQUE (clip_id, segmentation_version, first_word_seq, last_word_seq)
);
CREATE INDEX passages_fts_idx ON passages USING gin (fts);

-- Semantic search: one embedding per clip (its title, summary and quotes) and per passage. A row carries the
-- model that made it (`<model>@1024`), so a new model makes it pending again and the worker re-embeds it in
-- place. Clips and passages never change once stored, so nothing else makes a vector stale.
--
-- Embeddings are halfvec (16-bit floats, stored at unit length): half the size of vector, so three rows fit
-- in a page instead of one and a search reads a third as much, with the same rankings (similarities within
-- ~5e-5). With its row, a halfvec(1024) is just over the ~2 KB at which PostgreSQL would move it into TOAST
-- storage, where every search (which compares the query with every stored vector) would fetch each one again:
-- with 4 KB vectors that was 43k buffer reads for 7,200 vectors, and twice the time. MAIN keeps it in the row,
-- which it always fits. (Embeddings barely compress, so they're stored as they are.)
CREATE TABLE clip_vectors (
    clip_id bigint PRIMARY KEY REFERENCES clips (id),
    model_name text NOT NULL,
    embedding halfvec(1024) NOT NULL,
    embedded_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE clip_vectors ALTER COLUMN embedding SET STORAGE MAIN;

CREATE TABLE passage_vectors (
    passage_id bigint PRIMARY KEY REFERENCES passages (id),
    model_name text NOT NULL,
    embedding halfvec(1024) NOT NULL,
    embedded_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE passage_vectors ALTER COLUMN embedding SET STORAGE MAIN;

-- With the vectors in their rows, anything reading these tables for their other columns (what's embedded with
-- which model: GET /'s counts, the themes fingerprint, the worker's pending check, each run's embedded clip
-- count) would read every vector too. These indexes hold those columns, so such reads never touch the rows.
CREATE INDEX clip_vectors_lookup_idx ON clip_vectors (clip_id, model_name) INCLUDE (embedded_at);
CREATE INDEX passage_vectors_lookup_idx ON passage_vectors (passage_id, model_name) INCLUDE (embedded_at);

-- How the latest embedding attempt went (one row), so a failure shows in GET / and the UI rather than only in
-- the worker's log. Cleared by the next attempt that succeeds.
CREATE TABLE embedding_status (
    id boolean PRIMARY KEY DEFAULT TRUE CHECK (id),
    last_error text,
    last_error_at timestamptz
);
INSERT INTO embedding_status DEFAULT VALUES;

-- Compilations: ordered selections of clip word ranges, kept as immutable revisions.
--
-- A row in `compilations` is one revision. A compilation is every revision sharing a title, numbered 1, 2, …;
-- its ID is its first revision's ID (the clipit convention, so the API is the same). Items address words; their
-- times and transcript are derived and stored with them. Nothing in the API updates or deletes a revision, its
-- items, or a render record.
CREATE TABLE compilations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title text NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    revision integer NOT NULL CHECK (revision >= 1),
    metadata jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(metadata) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (title, revision)
);

-- The boundary words must exist in the item's transcript: their blocks by foreign key, and the words within
-- those blocks by the compilation_word_bounds trigger.
CREATE TABLE compilation_items (
    compilation_id bigint NOT NULL REFERENCES compilations (id),
    "position" integer NOT NULL CHECK ("position" >= 1),
    clip_id bigint NOT NULL REFERENCES clips (id),
    transcript_version_id bigint NOT NULL REFERENCES transcript_versions (id),
    first_word_seq integer NOT NULL,
    last_word_seq integer NOT NULL,
    start_ms bigint NOT NULL,
    end_ms bigint NOT NULL,
    first_word_block integer GENERATED ALWAYS AS (((first_word_seq - 1) / 256) * 256 + 1) STORED,
    last_word_block integer GENERATED ALWAYS AS (((last_word_seq - 1) / 256) * 256 + 1) STORED,
    PRIMARY KEY (compilation_id, "position"),
    CONSTRAINT compilation_first_word_block_fkey FOREIGN KEY (transcript_version_id, first_word_block)
        REFERENCES transcript_word_blocks (transcript_version_id, first_seq),
    CONSTRAINT compilation_last_word_block_fkey FOREIGN KEY (transcript_version_id, last_word_block)
        REFERENCES transcript_word_blocks (transcript_version_id, first_seq),
    CHECK (first_word_seq <= last_word_seq AND start_ms < end_ms)
);
CREATE INDEX compilation_items_clip_idx ON compilation_items (clip_id);

CREATE FUNCTION check_compilation_word_bounds() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.first_word_seq < 1 OR EXISTS (
        SELECT 1 FROM transcript_word_blocks b
        WHERE b.transcript_version_id = NEW.transcript_version_id
        AND ((b.first_seq = NEW.first_word_block AND b.last_seq < NEW.first_word_seq)
          OR (b.first_seq = NEW.last_word_block AND b.last_seq < NEW.last_word_seq))
    ) THEN
        RAISE EXCEPTION 'Compilation boundary word is outside its transcript'
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE CONSTRAINT TRIGGER compilation_word_bounds
    AFTER INSERT OR UPDATE ON compilation_items
    FOR EACH ROW EXECUTE FUNCTION check_compilation_word_bounds();

-- A render of a revision made outside Yolt, recorded so clip usage counts what shipped.
CREATE TABLE compilation_renders (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    revision_id bigint NOT NULL REFERENCES compilations (id),
    format text NOT NULL CHECK (format IN ('long', 'short')),
    output_path text NOT NULL,
    duration_ms bigint NOT NULL CHECK (duration_ms > 0),
    spec_path text,
    rendered_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX compilation_renders_revision_idx ON compilation_renders (revision_id);

CREATE TABLE compilation_render_positions (
    render_id bigint NOT NULL REFERENCES compilation_renders (id),
    "position" integer NOT NULL CHECK ("position" >= 1),
    PRIMARY KEY (render_id, "position")
);

-- Speakers: the people featured in an episode, inferred once per episode and correctable. A speaker is a
-- person by name, shared across episodes, so `speaker_id` filters work across the whole catalogue.
-- Attribution is per episode, never per clip.
CREATE TABLE speakers (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 200)
);
CREATE UNIQUE INDEX speakers_name_idx ON speakers (lower(name));

CREATE TABLE episode_speakers (
    episode_id bigint NOT NULL REFERENCES episodes (id),
    speaker_id bigint NOT NULL REFERENCES speakers (id),
    role text NOT NULL CHECK (role IN ('host', 'guest')),
    attribution_method text NOT NULL,  -- llm_metadata_inference | manual
    verified boolean NOT NULL DEFAULT false,
    PRIMARY KEY (episode_id, speaker_id)
);
CREATE INDEX episode_speakers_speaker_idx ON episode_speakers (speaker_id);

-- Channel subscriptions: follow a YouTube channel's uploads, its finished livestreams, or both. Yolt checks
-- each subscription's channel tabs every few hours (Settings) and keeps the newest long videos it finds, so
-- they can be clipped from the Subscriptions page.
CREATE TABLE subscriptions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    podcast_id bigint NOT NULL UNIQUE REFERENCES podcasts (id),
    handle text,  -- "@name", when the channel has one
    uploads boolean NOT NULL,
    streams boolean NOT NULL,  -- finished livestreams
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    -- The last check: when it finished and, if it failed, why (and how many times in a row). A check is due
    -- when one was asked for (a new subscription, a newly followed kind, "Check now") or the interval in
    -- Settings has passed; a failed scheduled check is retried after 1 and 5 minutes.
    checked_at timestamptz,
    check_error text,
    check_failures integer NOT NULL DEFAULT 0,
    -- Cleared by a check that started after it, so asking during a check gets another one.
    check_requested_at timestamptz DEFAULT now(),
    -- Auto-clip: with it on, a run (with the default instructions) is queued for each video the checks find
    -- from this moment on; NULL is off.
    autoclip_since timestamptz,
    CHECK (uploads OR streams)
);

-- Videos the checks found. They stay after an unsubscribe, like episodes do.
CREATE TABLE channel_videos (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    platform text NOT NULL,
    video_id text NOT NULL,
    podcast_id bigint NOT NULL REFERENCES podcasts (id),
    kind text NOT NULL CHECK (kind IN ('upload', 'stream')),
    title text NOT NULL,
    duration_ms bigint CHECK (duration_ms > 0),
    -- As precise as the channel page says it ("3 days ago"); an episode gets the exact time once clipped.
    published_at timestamptz,
    discovered_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    -- Auto-clipped at most once, and not at all if the video has a run already, so a run that failed or was
    -- cancelled, or a video clipped by hand, isn't queued again by itself.
    autoclipped_at timestamptz,
    UNIQUE (platform, video_id)
);
CREATE INDEX channel_videos_published_idx ON channel_videos (published_at DESC NULLS LAST, id DESC);
CREATE INDEX channel_videos_podcast_idx ON channel_videos (podcast_id);

-- The feed (the TV page) plays clips one after another. Each clip's plays there are counted so the feed
-- favours clips it hasn't shown yet: one row per clip, updated in place, not one per play.
CREATE TABLE feed_plays (
    clip_id bigint PRIMARY KEY REFERENCES clips (id),
    play_count integer NOT NULL CHECK (play_count > 0),
    last_played_at timestamptz NOT NULL DEFAULT now()
);
