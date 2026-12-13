--
-- PostgreSQL database dump
--


-- Dumped from database version 16.15
-- Dumped by pg_dump version 16.15

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: public; Type: SCHEMA; Schema: -; Owner: -
--

-- *not* creating schema, since initdb creates it


--
-- Name: SCHEMA public; Type: COMMENT; Schema: -; Owner: -
--

COMMENT ON SCHEMA public IS '';


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: _mcm_versions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public._mcm_versions (
    component text NOT NULL,
    version integer NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: entries; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.entries (
    kind text NOT NULL,
    id bigint NOT NULL,
    subkind text,
    title text NOT NULL,
    summary text,
    body text,
    tags text,
    project text,
    pinned boolean DEFAULT false NOT NULL,
    status text DEFAULT 'active'::text NOT NULL,
    superseded_by bigint,
    valid_until timestamp with time zone,
    hit_count integer DEFAULT 0 NOT NULL,
    last_hit_at timestamp with time zone,
    reinforcement_count integer DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    source_classification text,
    facets_json text,
    facets_text text,
    tsv tsvector GENERATED ALWAYS AS (((((setweight(to_tsvector('english'::regconfig, COALESCE(title, ''::text)), 'A'::"char") || setweight(to_tsvector('english'::regconfig, COALESCE(summary, ''::text)),
CASE
    WHEN (kind = 'rule'::text) THEN 'D'::"char"
    ELSE 'B'::"char"
END)) || setweight(to_tsvector('english'::regconfig, COALESCE(body, ''::text)), 'C'::"char")) || setweight(to_tsvector('english'::regconfig,
CASE
    WHEN (kind = 'rule'::text) THEN ''::text
    ELSE COALESCE(facets_text, ''::text)
END), 'C'::"char")) || setweight(to_tsvector('english'::regconfig, COALESCE(tags, ''::text)),
CASE
    WHEN (kind = 'rule'::text) THEN 'B'::"char"
    ELSE 'D'::"char"
END))) STORED
);


--
-- Name: entry_ids; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.entry_ids (
    kind text NOT NULL,
    next_id bigint NOT NULL
);


--
-- Name: errors; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.errors AS
 SELECT id,
    title AS pattern,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'context'::text) AS context,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'root_cause'::text) AS root_cause,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'fix'::text) AS fix,
    tags,
    project,
    pinned,
    created_at,
    source_classification
   FROM public.entries
  WHERE (kind = 'error'::text)
 OFFSET 0;


--
-- Name: knowledge; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.knowledge AS
 SELECT id,
    title AS topic,
    subkind AS kind,
    summary,
    body AS detail,
    tags,
    project,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'rationale'::text) AS rationale,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'alternatives'::text) AS alternatives,
    (((NULLIF(facets_json, ''::text))::jsonb -> 'references'::text))::text AS refs_json,
    hit_count,
    last_hit_at,
    reinforcement_count,
    pinned,
    created_at,
    updated_at,
    source_classification,
    status,
    superseded_by,
    valid_until,
    ((NULLIF(facets_json, ''::text))::jsonb -> 'subject_keys'::text) AS subject_keys,
    ((NULLIF(facets_json, ''::text))::jsonb -> 'governance_tags'::text) AS governance_tags,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'scope'::text) AS scope,
    ((NULLIF(facets_json, ''::text))::jsonb -> 'provenance'::text) AS provenance
   FROM public.entries
  WHERE (kind = 'knowledge'::text)
 OFFSET 0;


--
-- Name: negative_knowledge; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.negative_knowledge AS
 SELECT id,
    title AS category,
    summary AS what_failed,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'why_failed'::text) AS why_failed,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'correct_approach'::text) AS correct_approach,
    COALESCE(((NULLIF(facets_json, ''::text))::jsonb ->> 'severity'::text), 'normal'::text) AS severity,
    project,
    pinned,
    created_at,
    source_classification
   FROM public.entries
  WHERE (kind = 'negative'::text)
 OFFSET 0;


--
-- Name: recall_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.recall_log (
    id bigint NOT NULL,
    claim_id bigint NOT NULL,
    entity_type text DEFAULT 'knowledge'::text NOT NULL,
    principal text NOT NULL,
    reason text,
    recalled_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: recall_log_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.recall_log ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.recall_log_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: relations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.relations (
    id bigint NOT NULL,
    source_type text NOT NULL,
    source_id bigint NOT NULL,
    target_type text NOT NULL,
    target_id bigint NOT NULL,
    relation text NOT NULL,
    note text,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: relations_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.relations ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.relations_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: rule_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.rule_events (
    id bigint NOT NULL,
    rule_id bigint NOT NULL,
    event_type text NOT NULL,
    actor text DEFAULT 'nobody'::text NOT NULL,
    at timestamp with time zone DEFAULT now() NOT NULL,
    content_hash text,
    source_repo text,
    source_ref text,
    source_commit text,
    note text
);


--
-- Name: rule_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.rule_events ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.rule_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: rule_outcomes; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.rule_outcomes (
    id bigint NOT NULL,
    rule_id bigint NOT NULL,
    actor text DEFAULT 'nobody'::text NOT NULL,
    passed boolean NOT NULL,
    at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: rule_outcomes_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.rule_outcomes ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.rule_outcomes_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: rules; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.rules AS
 SELECT id,
    title,
    tags AS keywords,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'file_path'::text) AS file_path,
    summary AS description,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'category'::text) AS category,
    hit_count,
    last_hit_at,
    reinforcement_count,
    pinned,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'content_hash'::text) AS content_hash,
    COALESCE((((NULLIF(facets_json, ''::text))::jsonb ->> 'archived'::text))::boolean, false) AS archived,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'archived_at'::text) AS archived_at,
    created_at,
    updated_at,
    body AS content,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'created_by'::text) AS created_by,
    ((NULLIF(facets_json, ''::text))::jsonb ->> 'updated_by'::text) AS updated_by,
    COALESCE((((NULLIF(facets_json, ''::text))::jsonb ->> 'correct_count'::text))::integer, 0) AS correct_count,
    COALESCE((((NULLIF(facets_json, ''::text))::jsonb ->> 'incorrect_count'::text))::integer, 0) AS incorrect_count,
    valid_until,
    superseded_by,
    status,
    COALESCE((((NULLIF(facets_json, ''::text))::jsonb ->> 'importance'::text))::integer, 0) AS importance,
    COALESCE(((NULLIF(facets_json, ''::text))::jsonb ->> 'scope'::text), 'conditional'::text) AS scope,
    subkind AS kind,
    source_classification
   FROM public.entries
  WHERE (kind = 'rule'::text)
 OFFSET 0;


--
-- Name: session_metrics; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.session_metrics (
    id bigint NOT NULL,
    cc_session_id text NOT NULL,
    project text,
    first_seen_at text,
    ended_at timestamp with time zone DEFAULT now() NOT NULL,
    out_tokens bigint DEFAULT 0 NOT NULL,
    in_tokens bigint DEFAULT 0 NOT NULL,
    cache_read_tokens bigint DEFAULT 0 NOT NULL,
    cache_write_tokens bigint DEFAULT 0 NOT NULL,
    loc_added integer DEFAULT 0 NOT NULL,
    loc_removed integer DEFAULT 0 NOT NULL,
    loc_churned integer DEFAULT 0 NOT NULL,
    comment_lines_added integer DEFAULT 0 NOT NULL,
    code_lines_added integer DEFAULT 0 NOT NULL,
    edit_cycles_max integer DEFAULT 0 NOT NULL,
    fixation_events integer DEFAULT 0 NOT NULL,
    tool_failures integer DEFAULT 0 NOT NULL,
    extras_json text,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: session_metrics_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.session_metrics ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.session_metrics_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: sessions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sessions (
    id bigint NOT NULL,
    status text NOT NULL,
    current_task text,
    findings_summary text,
    next_steps text,
    blockers text,
    context_snapshot text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    principal text,
    workspace text,
    claims text
);


--
-- Name: sessions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.sessions ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.sessions_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: sieve_rejections; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sieve_rejections (
    id bigint NOT NULL,
    principal text NOT NULL,
    reason_code text NOT NULL,
    matched_pattern text,
    payload_excerpt text,
    rejected_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: sieve_rejections_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.sieve_rejections ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.sieve_rejections_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: snapshots; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.snapshots (
    id bigint NOT NULL,
    session_id bigint,
    sequence_num integer NOT NULL,
    goal text,
    progress text,
    open_questions text,
    blockers text,
    next_steps text,
    active_files text,
    key_decisions text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    claims text
);


--
-- Name: snapshots_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.snapshots ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.snapshots_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: token_ledger; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.token_ledger (
    id bigint NOT NULL,
    kind text NOT NULL,
    tokens bigint NOT NULL,
    at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: token_ledger_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.token_ledger ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.token_ledger_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: tokens; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tokens (
    id bigint NOT NULL,
    token_hash text NOT NULL,
    principal text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    revoked_at timestamp with time zone,
    last_used_at timestamp with time zone
);


--
-- Name: tokens_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.tokens ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.tokens_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Data for Name: _mcm_versions; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public._mcm_versions VALUES ('core', 23, '2026-12-13 22:19:34.236186+00');


--
-- Data for Name: entries; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.entries VALUES ('knowledge', 2, 'decision', 'mahjong scoring', 'old way', NULL, NULL, NULL, false, 'superseded', 1, NULL, 0, NULL, 0, '2026-12-13 20:30:16.636855+00', '2026-12-13 20:30:16.648764+00', NULL, '{}', 'decision', DEFAULT);
INSERT INTO public.entries VALUES ('negative', 1, NULL, 'measurement', 'counted sets', NULL, NULL, 'p1', false, 'active', NULL, NULL, 0, NULL, 0, '2026-12-13 20:30:16.661213+00', NULL, NULL, '{"correct_approach": "compare rankings", "severity": "high", "why_failed": "zebra counts hide order"}', 'zebra counts hide order compare rankings', DEFAULT);
INSERT INTO public.entries VALUES ('negative', 2, NULL, 'plain', 'nothing else set', NULL, NULL, NULL, true, 'active', NULL, NULL, 0, NULL, 0, '2026-12-13 20:30:16.668757+00', NULL, NULL, '{}', '', DEFAULT);
INSERT INTO public.entries VALUES ('error', 1, NULL, 'database is locked', NULL, NULL, 'sqlite', 'p1', false, 'active', NULL, NULL, 0, NULL, 0, '2026-12-13 20:30:16.676287+00', NULL, NULL, '{"context": "wal checkpoint", "fix": "retry once", "root_cause": "giraffe contention"}', 'wal checkpoint giraffe contention retry once', DEFAULT);
INSERT INTO public.entries VALUES ('error', 2, NULL, 'bare error', NULL, NULL, NULL, NULL, false, 'active', NULL, NULL, 0, NULL, 0, '2026-12-13 20:30:16.681442+00', NULL, NULL, '{}', '', DEFAULT);
INSERT INTO public.entries VALUES ('rule', 2, 'fact', 'Archived nudge', 'd', 'b', 'nudge', NULL, false, 'active', NULL, NULL, 0, NULL, 0, '2026-12-13 20:30:16.693126+00', '2026-12-13 20:30:16.697758+00', NULL, '{"archived": true, "archived_at": "2026-12-13T20:30:16.697758+00:00", "content_hash": "h2"}', '', DEFAULT);
INSERT INTO public.entries VALUES ('rule', 3, 'fact', 'Superseded nudge', NULL, 'b', 'nudge', NULL, false, 'superseded', 1, '2026-12-13 20:30:16.704456+00', 0, NULL, 0, '2026-12-13 20:30:16.700272+00', '2026-12-13 20:30:16.704456+00', NULL, '{}', '', DEFAULT);
INSERT INTO public.entries VALUES ('knowledge', 3, 'finding', 'claim about tiles', 'tiles are 144', NULL, NULL, NULL, false, 'active', NULL, NULL, 0, NULL, 2, '2026-12-13 20:30:16.64341+00', '2026-12-13 20:30:16.64341+00', NULL, '{"governance_tags": ["reviewed"], "provenance": [{"at": "2026-01-01", "source": "doc"}], "scope": "team", "subject_keys": ["tiles", "count"]}', 'finding', DEFAULT);
INSERT INTO public.entries VALUES ('rule', 1, 'directive', 'Nudge deadlock fix', 'desc', '# body
text', 'nudge,deadlock', NULL, true, 'active', NULL, '2036-12-10 20:30:16.737249+00', 5, NULL, 0, '2026-12-13 20:30:16.686874+00', '2026-12-13 20:30:16.73709+00', 'public', '{"category": "okapi", "content_hash": "h1", "correct_count": 2, "created_by": "alice", "file_path": "rules/x.md", "importance": 2, "incorrect_count": 1, "scope": "universal", "updated_by": "carol"}', 'okapi', DEFAULT);
INSERT INTO public.entries VALUES ('rule', 4, 'fact', 'Plain rule', NULL, NULL, 'plain', NULL, false, 'active', NULL, NULL, 0, NULL, 1, '2026-12-13 20:30:16.711108+00', '2026-12-13 20:30:16.711108+00', NULL, '{}', '', DEFAULT);
INSERT INTO public.entries VALUES ('knowledge', 1, 'finding', 'mahjong timer', 'turn clock', 'the body text', 'mj,timer', 'p1', true, 'active', NULL, '2031-01-02 03:04:05+00', 3, '2026-12-13 20:30:16.753783+00', 0, '2026-12-13 20:30:16.625196+00', '2026-12-13 20:30:16.625196+00', 'internal', '{"alternatives": "a sand timer", "rationale": "because", "references": [{"target": "x.py:1", "type": "file"}]}', 'finding', DEFAULT);


--
-- Data for Name: entry_ids; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.entry_ids VALUES ('knowledge', 4);
INSERT INTO public.entry_ids VALUES ('negative', 3);
INSERT INTO public.entry_ids VALUES ('error', 3);
INSERT INTO public.entry_ids VALUES ('rule', 5);


--
-- Data for Name: recall_log; Type: TABLE DATA; Schema: public; Owner: -
--



--
-- Data for Name: relations; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.relations VALUES (1, 'rule', 1, 'rule', 4, 'supports', NULL, '2026-12-13 20:30:16.743937+00');
INSERT INTO public.relations VALUES (2, 'knowledge', 1, 'error', 1, 'explains', NULL, '2026-12-13 20:30:16.745874+00');


--
-- Data for Name: rule_events; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.rule_events VALUES (1, 3, 'superseded', 'bob', '2026-12-13 20:30:16.704456+00', NULL, NULL, NULL, NULL, 'superseded_by:1');
INSERT INTO public.rule_events VALUES (2, 1, 'outcome', 'judge', '2026-12-13 20:30:16.719907+00', NULL, NULL, NULL, NULL, 'passed');
INSERT INTO public.rule_events VALUES (3, 1, 'outcome', 'judge2', '2026-12-13 20:30:16.72464+00', NULL, NULL, NULL, NULL, 'passed');
INSERT INTO public.rule_events VALUES (4, 1, 'outcome', 'judge', '2026-12-13 20:30:16.729532+00', NULL, NULL, NULL, NULL, 'failed');
INSERT INTO public.rule_events VALUES (5, 4, 'outcome', 'alice', '2026-12-13 20:30:16.734026+00', NULL, NULL, NULL, NULL, 'passed (self-report, uncounted)');
INSERT INTO public.rule_events VALUES (6, 1, 'metadata', 'carol', '2026-12-13 20:30:16.73709+00', NULL, NULL, NULL, NULL, 'importance=2, scope=universal, kind=directive, valid_until=2036-12-10 20:30:16.737249+00:00');
INSERT INTO public.rule_events VALUES (7, 1, 'created', 'alice', '2026-12-13 20:30:16.742261+00', 'h1', NULL, NULL, NULL, 'first');


--
-- Data for Name: rule_outcomes; Type: TABLE DATA; Schema: public; Owner: -
--

INSERT INTO public.rule_outcomes VALUES (1, 1, 'judge', true, '2026-12-13 20:30:16.719907+00');
INSERT INTO public.rule_outcomes VALUES (2, 1, 'judge2', true, '2026-12-13 20:30:16.72464+00');
INSERT INTO public.rule_outcomes VALUES (3, 1, 'judge', false, '2026-12-13 20:30:16.729532+00');
INSERT INTO public.rule_outcomes VALUES (4, 4, 'alice', true, '2026-12-13 20:30:16.734026+00');


--
-- Data for Name: session_metrics; Type: TABLE DATA; Schema: public; Owner: -
--



--
-- Data for Name: sessions; Type: TABLE DATA; Schema: public; Owner: -
--



--
-- Data for Name: sieve_rejections; Type: TABLE DATA; Schema: public; Owner: -
--



--
-- Data for Name: snapshots; Type: TABLE DATA; Schema: public; Owner: -
--



--
-- Data for Name: token_ledger; Type: TABLE DATA; Schema: public; Owner: -
--



--
-- Data for Name: tokens; Type: TABLE DATA; Schema: public; Owner: -
--



--
-- Name: recall_log_id_seq; Type: SEQUENCE SET; Schema: public; Owner: -
--

SELECT pg_catalog.setval('public.recall_log_id_seq', 1, false);


--
-- Name: relations_id_seq; Type: SEQUENCE SET; Schema: public; Owner: -
--

SELECT pg_catalog.setval('public.relations_id_seq', 2, true);


--
-- Name: rule_events_id_seq; Type: SEQUENCE SET; Schema: public; Owner: -
--

SELECT pg_catalog.setval('public.rule_events_id_seq', 7, true);


--
-- Name: rule_outcomes_id_seq; Type: SEQUENCE SET; Schema: public; Owner: -
--

SELECT pg_catalog.setval('public.rule_outcomes_id_seq', 4, true);


--
-- Name: session_metrics_id_seq; Type: SEQUENCE SET; Schema: public; Owner: -
--

SELECT pg_catalog.setval('public.session_metrics_id_seq', 1, false);


--
-- Name: sessions_id_seq; Type: SEQUENCE SET; Schema: public; Owner: -
--

SELECT pg_catalog.setval('public.sessions_id_seq', 1, false);


--
-- Name: sieve_rejections_id_seq; Type: SEQUENCE SET; Schema: public; Owner: -
--

SELECT pg_catalog.setval('public.sieve_rejections_id_seq', 1, false);


--
-- Name: snapshots_id_seq; Type: SEQUENCE SET; Schema: public; Owner: -
--

SELECT pg_catalog.setval('public.snapshots_id_seq', 1, false);


--
-- Name: token_ledger_id_seq; Type: SEQUENCE SET; Schema: public; Owner: -
--

SELECT pg_catalog.setval('public.token_ledger_id_seq', 1, false);


--
-- Name: tokens_id_seq; Type: SEQUENCE SET; Schema: public; Owner: -
--

SELECT pg_catalog.setval('public.tokens_id_seq', 1, false);


--
-- Name: _mcm_versions _mcm_versions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public._mcm_versions
    ADD CONSTRAINT _mcm_versions_pkey PRIMARY KEY (component);


--
-- Name: entries entries_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.entries
    ADD CONSTRAINT entries_pkey PRIMARY KEY (kind, id);


--
-- Name: entry_ids entry_ids_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.entry_ids
    ADD CONSTRAINT entry_ids_pkey PRIMARY KEY (kind);


--
-- Name: recall_log recall_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.recall_log
    ADD CONSTRAINT recall_log_pkey PRIMARY KEY (id);


--
-- Name: relations relations_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.relations
    ADD CONSTRAINT relations_pkey PRIMARY KEY (id);


--
-- Name: relations relations_source_type_source_id_target_type_target_id_relat_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.relations
    ADD CONSTRAINT relations_source_type_source_id_target_type_target_id_relat_key UNIQUE (source_type, source_id, target_type, target_id, relation);


--
-- Name: rule_events rule_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rule_events
    ADD CONSTRAINT rule_events_pkey PRIMARY KEY (id);


--
-- Name: rule_outcomes rule_outcomes_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rule_outcomes
    ADD CONSTRAINT rule_outcomes_pkey PRIMARY KEY (id);


--
-- Name: session_metrics session_metrics_cc_session_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_metrics
    ADD CONSTRAINT session_metrics_cc_session_id_key UNIQUE (cc_session_id);


--
-- Name: session_metrics session_metrics_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_metrics
    ADD CONSTRAINT session_metrics_pkey PRIMARY KEY (id);


--
-- Name: sessions sessions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sessions
    ADD CONSTRAINT sessions_pkey PRIMARY KEY (id);


--
-- Name: sieve_rejections sieve_rejections_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sieve_rejections
    ADD CONSTRAINT sieve_rejections_pkey PRIMARY KEY (id);


--
-- Name: snapshots snapshots_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.snapshots
    ADD CONSTRAINT snapshots_pkey PRIMARY KEY (id);


--
-- Name: token_ledger token_ledger_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.token_ledger
    ADD CONSTRAINT token_ledger_pkey PRIMARY KEY (id);


--
-- Name: tokens tokens_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tokens
    ADD CONSTRAINT tokens_pkey PRIMARY KEY (id);


--
-- Name: tokens tokens_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tokens
    ADD CONSTRAINT tokens_token_hash_key UNIQUE (token_hash);


--
-- Name: idx_entries_pinned; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_entries_pinned ON public.entries USING btree (pinned) WHERE pinned;


--
-- Name: idx_entries_project; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_entries_project ON public.entries USING btree (project) WHERE (project IS NOT NULL);


--
-- Name: idx_entries_tsv; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_entries_tsv ON public.entries USING gin (tsv);


--
-- Name: idx_recall_log_claim; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_recall_log_claim ON public.recall_log USING btree (claim_id);


--
-- Name: idx_relations_source; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_relations_source ON public.relations USING btree (source_type, source_id);


--
-- Name: idx_relations_target; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_relations_target ON public.relations USING btree (target_type, target_id);


--
-- Name: idx_rule_events_rule_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_rule_events_rule_at ON public.rule_events USING btree (rule_id, at DESC);


--
-- Name: idx_rule_outcomes_rule; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_rule_outcomes_rule ON public.rule_outcomes USING btree (rule_id);


--
-- Name: idx_sieve_rejections_principal; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_sieve_rejections_principal ON public.sieve_rejections USING btree (principal);


--
-- Name: idx_sieve_rejections_reason; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_sieve_rejections_reason ON public.sieve_rejections USING btree (reason_code);


--
-- Name: idx_snapshots_session; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_snapshots_session ON public.snapshots USING btree (session_id, sequence_num);


--
-- Name: idx_tokens_principal; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_tokens_principal ON public.tokens USING btree (principal);


--
-- Name: snapshots snapshots_session_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.snapshots
    ADD CONSTRAINT snapshots_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.sessions(id);


--
-- PostgreSQL database dump complete
--


