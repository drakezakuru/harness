"""C10 находки: идентичность предложения, материальные ревизии, доказательства, карточки и память решений.

Карточка (`findings`) — одна на (владелец, материальная ревизия). Решения taken/skip живут отдельно
(`offer_decisions`, ключ владелец + ревизия) и не удаляются вместе с карточкой. Доказательства неизменяемы;
обычные карточки старше срока удаляет только роль retention, избранные и их доказательства — никогда.
"""

from alembic import op
from swarmdeck.db import ddl

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

_STATEMENTS = [
    """
CREATE TABLE offer_identities (
    offer_identity_id     uuid PRIMARY KEY,
    service_id            text NOT NULL,
    offer_kind            text NOT NULL,
    plan_ref              text NOT NULL DEFAULT '',
    campaign_ref          text NOT NULL DEFAULT '',
    normalization_version bigint NOT NULL,
    created_at            timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_offer_identities UNIQUE (service_id, offer_kind, plan_ref, campaign_ref, normalization_version),
    CONSTRAINT ck_offer_identities_kind CHECK (offer_kind IN ('llm', 'hosting', 'proxy', 'other')),
    CONSTRAINT ck_offer_identities_version CHECK (normalization_version >= 1)
)""",
    """
CREATE TABLE offer_revisions (
    offer_revision_id           uuid PRIMARY KEY,
    offer_identity_id           uuid NOT NULL REFERENCES offer_identities (offer_identity_id),
    normalization_version       bigint NOT NULL,
    material_digest             text NOT NULL,
    previous_offer_revision_id  uuid REFERENCES offer_revisions (offer_revision_id),
    change_summary              text,
    terms                       jsonb NOT NULL,
    assessment                  jsonb NOT NULL,
    created_at                  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_offer_revisions_digest UNIQUE (offer_identity_id, material_digest),
    CONSTRAINT ck_offer_revisions_digest CHECK (material_digest ~ '^sha256:[0-9a-f]{64}$'),
    CONSTRAINT ck_offer_revisions_previous CHECK (
        (previous_offer_revision_id IS NULL) = (change_summary IS NULL))
)""",
    """
CREATE TABLE evidence (
    evidence_id        uuid PRIMARY KEY,
    operation_id       uuid NOT NULL REFERENCES external_operations (operation_id),
    artifact_id        uuid NOT NULL REFERENCES artifacts (artifact_id),
    producer           text NOT NULL,
    url                text,
    source_kind        text NOT NULL,
    observation_status text NOT NULL,
    observed_at        timestamptz NOT NULL,
    content_digest     text NOT NULL,
    classification     text NOT NULL,
    quote              text,
    quote_locator      text,
    interpretation     text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_evidence_producer CHECK (producer IN ('fetch', 'browser', 'tgreader')),
    CONSTRAINT ck_evidence_source CHECK (source_kind IN ('official', 'secondary', 'unknown')),
    CONSTRAINT ck_evidence_status CHECK (observation_status IN ('available', 'unavailable', 'challenge', 'partial')),
    CONSTRAINT ck_evidence_class CHECK (classification IN ('owner_private', 'model_safe', 'secret')),
    CONSTRAINT ck_evidence_digest CHECK (content_digest ~ '^sha256:[0-9a-f]{64}$'),
    CONSTRAINT ck_evidence_secret CHECK (classification <> 'secret' OR (quote IS NULL AND interpretation IS NULL))
)""",
    "CREATE TRIGGER evidence_immutable BEFORE UPDATE ON evidence FOR EACH ROW EXECUTE FUNCTION swarmdeck_immutable_row()",
    """
CREATE TABLE findings (
    finding_id          uuid PRIMARY KEY,
    revision            bigint NOT NULL DEFAULT 1,
    owner_id            uuid NOT NULL,
    offer_identity_id   uuid NOT NULL REFERENCES offer_identities (offer_identity_id),
    offer_revision_id   uuid NOT NULL REFERENCES offer_revisions (offer_revision_id),
    status              text NOT NULL DEFAULT 'new',
    favorite            boolean NOT NULL DEFAULT false,
    verification_status text NOT NULL DEFAULT 'unconfirmed',
    verified_at         timestamptz,
    profile_refs        uuid[] NOT NULL DEFAULT '{}',
    created_at          timestamptz NOT NULL DEFAULT now(),
    last_seen_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_findings_owner_revision UNIQUE (owner_id, offer_revision_id),
    CONSTRAINT ck_findings_revision CHECK (revision >= 1),
    CONSTRAINT ck_findings_status CHECK (status IN ('new', 'later', 'taken', 'skip')),
    CONSTRAINT ck_findings_verification CHECK (verification_status IN
        ('confirmed_terms', 'unconfirmed', 'changed_terms', 'expired')),
    CONSTRAINT ck_findings_verified CHECK (verification_status <> 'confirmed_terms' OR verified_at IS NOT NULL)
)""",
    "CREATE INDEX ix_findings_owner_created ON findings (owner_id, created_at DESC, finding_id)",
    "CREATE INDEX ix_findings_purge ON findings (created_at) WHERE NOT favorite",
    """
CREATE TABLE finding_evidence (
    finding_id  uuid NOT NULL REFERENCES findings (finding_id) ON DELETE CASCADE,
    evidence_id uuid NOT NULL REFERENCES evidence (evidence_id),
    PRIMARY KEY (finding_id, evidence_id)
)""",
    "CREATE INDEX ix_finding_evidence_evidence ON finding_evidence (evidence_id)",
    """
CREATE TABLE offer_decisions (
    owner_id          uuid NOT NULL,
    offer_revision_id uuid NOT NULL REFERENCES offer_revisions (offer_revision_id),
    decision          text NOT NULL,
    decided_at        timestamptz NOT NULL DEFAULT now(),
    command_id        uuid,
    PRIMARY KEY (owner_id, offer_revision_id),
    CONSTRAINT ck_offer_decisions_decision CHECK (decision IN ('taken', 'skip'))
)""",
]


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)
    ddl.monotonic(op, "findings", "revision")
    ddl.grant_runtime(op, "offer_identities", "SELECT", "INSERT")
    ddl.grant_runtime(op, "offer_revisions", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "evidence", "SELECT", "INSERT")
    ddl.grant_runtime(op, "findings", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "finding_evidence", "SELECT", "INSERT")
    # DELETE нужен только для явной отмены решения самим владельцем (`later`); срок хранения решений не трогает
    ddl.grant_runtime(op, "offer_decisions", "SELECT", "INSERT", "UPDATE", "DELETE")
    for table in ("findings", "finding_evidence", "evidence"):
        ddl.grant_retention(op, table, "SELECT", "DELETE")
    ddl.grant_retention(op, "artifact_pins", "SELECT")
