-- migration:owner_truth_echo_answer_turns
-- A retry receipt is not a memory or a citation. The response body expires
-- independently of the digest that prevents a late retry from generating again.
CREATE TABLE owner_truth.echo_answer_turns (
    vault_id TEXT NOT NULL REFERENCES owner_truth.vaults(vault_id) ON DELETE CASCADE,
    owner_subject_id TEXT NOT NULL,
    persona_scope TEXT NOT NULL CHECK (persona_scope = 'personal'),
    product_session_id TEXT NOT NULL CHECK (length(product_session_id) BETWEEN 1 AND 128),
    client_turn_id TEXT NOT NULL CHECK (length(client_turn_id) BETWEEN 1 AND 128),
    ordinal BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    request_hash TEXT NOT NULL,
    authority_epoch BIGINT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('processing','answered','failed','expired','superseded')),
    body JSONB,
    expires_at TIMESTAMPTZ NOT NULL,
    forget_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (vault_id, owner_subject_id, persona_scope, product_session_id, client_turn_id)
);
CREATE INDEX echo_turn_latest ON owner_truth.echo_answer_turns
    (vault_id,owner_subject_id,persona_scope,product_session_id,ordinal DESC);
CREATE INDEX echo_turn_expiry ON owner_truth.echo_answer_turns(expires_at) WHERE body IS NOT NULL;
CREATE INDEX echo_turn_forget ON owner_truth.echo_answer_turns(forget_at);
