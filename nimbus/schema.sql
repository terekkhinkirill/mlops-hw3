CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS agent;
CREATE SCHEMA IF NOT EXISTS business;

CREATE TABLE IF NOT EXISTS agent.schema_version(version integer PRIMARY KEY);
INSERT INTO agent.schema_version VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS agent.namespaces(name text PRIMARY KEY, created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS agent.documents(
 namespace text NOT NULL, document_id text NOT NULL, version integer NOT NULL,
 title text NOT NULL, body text NOT NULL, scope text NOT NULL CHECK(scope IN ('public','tenant','operator')),
 tenant_id text, status text NOT NULL, source_kind text NOT NULL, source_hash text NOT NULL,
 PRIMARY KEY(namespace,document_id,version));
CREATE TABLE IF NOT EXISTS agent.chunks(
 namespace text NOT NULL, document_id text NOT NULL, version integer NOT NULL, chunk_id integer NOT NULL,
 body text NOT NULL, embedding vector(1024) NOT NULL, index_version text NOT NULL,
 PRIMARY KEY(namespace,document_id,version,chunk_id),
 FOREIGN KEY(namespace,document_id,version) REFERENCES agent.documents ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS agent.memories(
 namespace text NOT NULL, owner text NOT NULL, memory_key text NOT NULL,
 memory_id uuid NOT NULL, version integer NOT NULL, body text NOT NULL,
 deleted boolean NOT NULL DEFAULT false, updated_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(namespace,owner,memory_key), UNIQUE(namespace,memory_id));
CREATE TABLE IF NOT EXISTS agent.memory_vectors(
 namespace text NOT NULL, owner text NOT NULL, memory_id uuid NOT NULL, version integer NOT NULL,
 embedding vector(1024) NOT NULL, PRIMARY KEY(namespace,owner,memory_id,version));
CREATE TABLE IF NOT EXISTS agent.sessions(
 id uuid PRIMARY KEY, namespace text NOT NULL, owner text NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS agent.requests(
 id uuid PRIMARY KEY, namespace text NOT NULL, owner text NOT NULL,
 session_id uuid NOT NULL REFERENCES agent.sessions, idempotency_key text NOT NULL,
 content_hash text NOT NULL, user_text text NOT NULL, state text NOT NULL,
 answer text NOT NULL DEFAULT '', config jsonb NOT NULL,
 metrics jsonb NOT NULL DEFAULT '{}', trace jsonb NOT NULL DEFAULT '{}',
 created_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
 UNIQUE(namespace,owner,idempotency_key));
CREATE TABLE IF NOT EXISTS agent.messages(
 id bigserial PRIMARY KEY, session_id uuid NOT NULL REFERENCES agent.sessions,
 request_id uuid NOT NULL REFERENCES agent.requests, role text NOT NULL, content text NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS agent.proposals(
 id uuid PRIMARY KEY, namespace text NOT NULL, owner text NOT NULL,
 session_id uuid NOT NULL REFERENCES agent.sessions, payload jsonb NOT NULL,
 payload_hash text NOT NULL, state text NOT NULL DEFAULT 'pending',
 created_at timestamptz NOT NULL DEFAULT now(), ticket_id text);
CREATE TABLE IF NOT EXISTS agent.faults(
 namespace text NOT NULL, name text NOT NULL, remaining integer NOT NULL,
 PRIMARY KEY(namespace,name));
CREATE TABLE IF NOT EXISTS business.accounts(
 namespace text NOT NULL, tenant_id text NOT NULL, payload jsonb NOT NULL,
 PRIMARY KEY(namespace,tenant_id));
CREATE TABLE IF NOT EXISTS business.statuses(
 namespace text NOT NULL, region text NOT NULL, service_id text NOT NULL, payload jsonb NOT NULL,
 PRIMARY KEY(namespace,region,service_id));
CREATE TABLE IF NOT EXISTS business.tickets(
 namespace text NOT NULL, ticket_id text NOT NULL, owner text NOT NULL, tenant_id text NOT NULL,
 payload jsonb NOT NULL, PRIMARY KEY(namespace,ticket_id));
CREATE TABLE IF NOT EXISTS business.writes(
 namespace text NOT NULL, owner text NOT NULL, idempotency_key text NOT NULL,
 payload_hash text NOT NULL, result jsonb NOT NULL,
 PRIMARY KEY(namespace,owner,idempotency_key));
CREATE TABLE IF NOT EXISTS business.confirmations(
 namespace text NOT NULL, owner text NOT NULL, proposal_id uuid NOT NULL,
 payload_hash text NOT NULL, result jsonb NOT NULL,
 PRIMARY KEY(namespace,owner,proposal_id));
