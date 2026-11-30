PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS asd_meta (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    schema_version INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS asd_settings (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    global_paused INTEGER NOT NULL DEFAULT 1 CHECK (global_paused IN (0, 1)),
    pause_reason TEXT NOT NULL DEFAULT 'MVP 默认关闭自动发送',
    updated_by_user_id INTEGER,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0)
);

CREATE TABLE IF NOT EXISTS asd_campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    country_code TEXT NOT NULL,
    country_name TEXT NOT NULL DEFAULT '',
    target_customer_type TEXT NOT NULL,
    target_industry TEXT NOT NULL DEFAULT '',
    product_direction TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'en',
    search_depth TEXT NOT NULL DEFAULT 'deep'
        CHECK (search_depth IN ('quick', 'standard', 'deep')),
    score_threshold INTEGER NOT NULL DEFAULT 70
        CHECK (score_threshold BETWEEN 70 AND 100),
    daily_limit INTEGER NOT NULL DEFAULT 10
        CHECK (daily_limit BETWEEN 1 AND 500),
    compliance_status TEXT NOT NULL DEFAULT 'unconfirmed'
        CHECK (compliance_status IN ('unconfirmed', 'allowed', 'prohibited')),
    sender_identity_ready INTEGER NOT NULL DEFAULT 0
        CHECK (sender_identity_ready IN (0, 1)),
    budget_available INTEGER NOT NULL DEFAULT 0
        CHECK (budget_available IN (0, 1)),
    automation_enabled INTEGER NOT NULL DEFAULT 0
        CHECK (automation_enabled IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN (
            'draft', 'pending_approval', 'approved', 'running',
            'paused', 'completed', 'error_stopped'
        )),
    owner_user_id INTEGER,
    approved_by_user_id INTEGER,
    approved_at TEXT,
    paused_reason TEXT NOT NULL DEFAULT '',
    created_by_user_id INTEGER,
    updated_by_user_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0)
);

CREATE INDEX IF NOT EXISTS idx_asd_campaigns_status
    ON asd_campaigns(status, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_asd_campaigns_owner
    ON asd_campaigns(owner_user_id, updated_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS asd_companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    website TEXT NOT NULL,
    normalized_domain TEXT NOT NULL COLLATE NOCASE UNIQUE,
    country_code TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    industry TEXT NOT NULL DEFAULT '',
    company_type TEXT NOT NULL DEFAULT '',
    employee_range TEXT NOT NULL DEFAULT '',
    revenue_range TEXT NOT NULL DEFAULT '',
    business_summary TEXT NOT NULL DEFAULT '',
    profile_summary TEXT NOT NULL DEFAULT '',
    ai_inferences_json TEXT NOT NULL DEFAULT '{}',
    profile_confidence REAL,
    profile_provider TEXT NOT NULL DEFAULT '',
    profile_model TEXT NOT NULL DEFAULT '',
    evidence_conflict INTEGER NOT NULL DEFAULT 0
        CHECK (evidence_conflict IN (0, 1)),
    crm_stage TEXT NOT NULL DEFAULT 'new'
        CHECK (crm_stage IN (
            'new', 'contacted', 'engaged', 'replied', 'qualified_inquiry',
            'quoting', 'sample_negotiation', 'won', 'on_hold',
            'invalid_rejected'
        )),
    assigned_user_id INTEGER,
    last_contact_at TEXT,
    next_action_at TEXT,
    notes TEXT NOT NULL DEFAULT '',
    created_by_user_id INTEGER,
    updated_by_user_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    CHECK (profile_confidence IS NULL OR profile_confidence BETWEEN 0 AND 1)
);

CREATE INDEX IF NOT EXISTS idx_asd_companies_stage
    ON asd_companies(crm_stage, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_asd_companies_assigned
    ON asd_companies(assigned_user_id, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_asd_companies_name
    ON asd_companies(name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS asd_campaign_companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL
        REFERENCES asd_campaigns(id) ON DELETE CASCADE,
    company_id INTEGER NOT NULL
        REFERENCES asd_companies(id) ON DELETE CASCADE,
    discovery_source TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL DEFAULT 'candidate'
        CHECK (status IN (
            'candidate', 'profiled', 'scored', 'qualified', 'blocked', 'archived'
        )),
    owner_user_id INTEGER,
    created_by_user_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    UNIQUE (campaign_id, company_id)
);

CREATE INDEX IF NOT EXISTS idx_asd_campaign_companies_campaign
    ON asd_campaign_companies(campaign_id, status, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_asd_campaign_companies_company
    ON asd_campaign_companies(company_id, updated_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS asd_ai_analysis_leases (
    campaign_id INTEGER NOT NULL
        REFERENCES asd_campaigns(id) ON DELETE CASCADE,
    company_id INTEGER NOT NULL
        REFERENCES asd_companies(id) ON DELETE CASCADE,
    lease_token TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (campaign_id, company_id)
);

CREATE TABLE IF NOT EXISTS asd_contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL
        REFERENCES asd_companies(id) ON DELETE CASCADE,
    name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    department TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL,
    normalized_email TEXT NOT NULL COLLATE NOCASE UNIQUE,
    contact_type TEXT NOT NULL DEFAULT 'named'
        CHECK (contact_type IN ('named', 'public_business')),
    verification_status TEXT NOT NULL DEFAULT 'unverified'
        CHECK (verification_status IN (
            'unverified', 'valid', 'catch_all', 'invalid', 'risky'
        )),
    source_url TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    is_primary INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
    created_by_user_id INTEGER,
    updated_by_user_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0)
);

CREATE INDEX IF NOT EXISTS idx_asd_contacts_company
    ON asd_contacts(company_id, is_primary DESC, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_asd_contacts_verification
    ON asd_contacts(verification_status, updated_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS asd_evidence_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL
        REFERENCES asd_companies(id) ON DELETE CASCADE,
    source_url TEXT NOT NULL,
    canonical_url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    supported_field TEXT NOT NULL,
    excerpt TEXT NOT NULL,
    excerpt_hash TEXT NOT NULL,
    fact_kind TEXT NOT NULL DEFAULT 'source_fact'
        CHECK (fact_kind IN ('source_fact', 'ai_inference', 'human_confirmed')),
    source_kind TEXT NOT NULL DEFAULT 'manual'
        CHECK (source_kind IN (
            'manual', 'company_website', 'provider', 'public_web', 'authoritative'
        )),
    credibility TEXT NOT NULL DEFAULT 'medium'
        CHECK (credibility IN ('low', 'medium', 'high')),
    observed_at TEXT NOT NULL,
    has_conflict INTEGER NOT NULL DEFAULT 0 CHECK (has_conflict IN (0, 1)),
    created_by_user_id INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE (company_id, canonical_url, supported_field, excerpt_hash)
);

CREATE INDEX IF NOT EXISTS idx_asd_evidence_company
    ON asd_evidence_items(company_id, observed_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_asd_evidence_kind
    ON asd_evidence_items(fact_kind, credibility, observed_at DESC);

CREATE TABLE IF NOT EXISTS asd_company_scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL
        REFERENCES asd_campaigns(id) ON DELETE CASCADE,
    company_id INTEGER NOT NULL
        REFERENCES asd_companies(id) ON DELETE CASCADE,
    icp_fit INTEGER NOT NULL CHECK (icp_fit BETWEEN 0 AND 25),
    product_fit INTEGER NOT NULL CHECK (product_fit BETWEEN 0 AND 25),
    procurement_likelihood INTEGER NOT NULL
        CHECK (procurement_likelihood BETWEEN 0 AND 15),
    business_strength INTEGER NOT NULL CHECK (business_strength BETWEEN 0 AND 10),
    contact_reliability INTEGER NOT NULL
        CHECK (contact_reliability BETWEEN 0 AND 10),
    evidence_sufficiency INTEGER NOT NULL
        CHECK (evidence_sufficiency BETWEEN 0 AND 10),
    compliance_suitability INTEGER NOT NULL
        CHECK (compliance_suitability BETWEEN 0 AND 5),
    total_score INTEGER NOT NULL CHECK (total_score BETWEEN 0 AND 100),
    rationale TEXT NOT NULL DEFAULT '',
    confidence REAL,
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    rules_version TEXT NOT NULL DEFAULT 'v1',
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    score_revision INTEGER NOT NULL CHECK (score_revision > 0),
    is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
    created_by_user_id INTEGER,
    created_at TEXT NOT NULL,
    CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
    UNIQUE (campaign_id, company_id, score_revision)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_asd_scores_one_current
    ON asd_company_scores(campaign_id, company_id)
    WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS idx_asd_scores_total
    ON asd_company_scores(campaign_id, is_current, total_score DESC, id DESC);

CREATE TABLE IF NOT EXISTS asd_product_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_product_id INTEGER,
    product_code TEXT NOT NULL COLLATE NOCASE UNIQUE,
    name_zh TEXT NOT NULL DEFAULT '',
    name_en TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    keywords_json TEXT NOT NULL DEFAULT '[]',
    exclude_words_json TEXT NOT NULL DEFAULT '[]',
    target_industries_json TEXT NOT NULL DEFAULT '[]',
    customer_types_json TEXT NOT NULL DEFAULT '[]',
    use_cases_json TEXT NOT NULL DEFAULT '[]',
    specs TEXT NOT NULL DEFAULT '',
    moq TEXT NOT NULL DEFAULT '',
    lead_time TEXT NOT NULL DEFAULT '',
    certifications TEXT NOT NULL DEFAULT '',
    sales_countries_json TEXT NOT NULL DEFAULT '[]',
    description TEXT NOT NULL DEFAULT '',
    review_status TEXT NOT NULL DEFAULT 'draft'
        CHECK (review_status IN ('draft', 'pending_review', 'approved', 'disabled')),
    approved_by_user_id INTEGER,
    approved_at TEXT,
    profile_version INTEGER NOT NULL DEFAULT 1 CHECK (profile_version > 0),
    created_by_user_id INTEGER,
    updated_by_user_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_asd_products_external
    ON asd_product_profiles(external_product_id)
    WHERE external_product_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_asd_products_review
    ON asd_product_profiles(review_status, updated_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS asd_product_recommendations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL
        REFERENCES asd_campaigns(id) ON DELETE CASCADE,
    company_id INTEGER NOT NULL
        REFERENCES asd_companies(id) ON DELETE CASCADE,
    product_profile_id INTEGER NOT NULL
        REFERENCES asd_product_profiles(id) ON DELETE RESTRICT,
    product_profile_version INTEGER NOT NULL CHECK (product_profile_version > 0),
    reason TEXT NOT NULL,
    confidence REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    missing_information TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'suggested'
        CHECK (status IN ('suggested', 'confirmed', 'rejected')),
    created_by_user_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    UNIQUE (campaign_id, company_id, product_profile_id, product_profile_version)
);

CREATE INDEX IF NOT EXISTS idx_asd_recommendations_company
    ON asd_product_recommendations(campaign_id, company_id, status, id DESC);

CREATE TABLE IF NOT EXISTS asd_email_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL
        REFERENCES asd_campaigns(id) ON DELETE CASCADE,
    company_id INTEGER NOT NULL
        REFERENCES asd_companies(id) ON DELETE CASCADE,
    contact_id INTEGER NOT NULL
        REFERENCES asd_contacts(id) ON DELETE RESTRICT,
    recommendation_id INTEGER
        REFERENCES asd_product_recommendations(id) ON DELETE SET NULL,
    sequence_day INTEGER NOT NULL CHECK (sequence_day IN (0, 3, 7, 14)),
    language TEXT NOT NULL DEFAULT 'en',
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    locked_sections_json TEXT NOT NULL DEFAULT '[]',
    generation_source TEXT NOT NULL DEFAULT 'manual'
        CHECK (generation_source IN ('manual', 'ai', 'local_safe_fallback')),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'ready', 'approved', 'queued', 'cancelled')),
    draft_version INTEGER NOT NULL DEFAULT 1 CHECK (draft_version > 0),
    created_by_user_id INTEGER,
    updated_by_user_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    UNIQUE (campaign_id, company_id, contact_id, sequence_day)
);

CREATE INDEX IF NOT EXISTS idx_asd_email_drafts_campaign
    ON asd_email_drafts(campaign_id, company_id, status, sequence_day);

CREATE TABLE IF NOT EXISTS asd_email_draft_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL
        REFERENCES asd_email_drafts(id) ON DELETE CASCADE,
    draft_version INTEGER NOT NULL CHECK (draft_version > 0),
    language TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    locked_sections_json TEXT NOT NULL DEFAULT '[]',
    generation_source TEXT NOT NULL
        CHECK (generation_source IN ('manual', 'ai', 'local_safe_fallback')),
    status TEXT NOT NULL,
    saved_by_user_id INTEGER,
    saved_at TEXT NOT NULL,
    UNIQUE (draft_id, draft_version)
);

CREATE TABLE IF NOT EXISTS asd_outbound_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL
        REFERENCES asd_email_drafts(id) ON DELETE RESTRICT,
    draft_version INTEGER NOT NULL CHECK (draft_version > 0),
    campaign_id INTEGER NOT NULL
        REFERENCES asd_campaigns(id) ON DELETE CASCADE,
    company_id INTEGER NOT NULL
        REFERENCES asd_companies(id) ON DELETE CASCADE,
    contact_id INTEGER NOT NULL
        REFERENCES asd_contacts(id) ON DELETE RESTRICT,
    idempotency_key TEXT NOT NULL UNIQUE,
    scheduled_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state IN (
            'draft', 'ready', 'queued', 'locked', 'sending', 'sent',
            'failed', 'send_unknown', 'cancelled'
        )),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    provider_message_id TEXT NOT NULL DEFAULT '',
    last_error_code TEXT NOT NULL DEFAULT '',
    last_error_message TEXT NOT NULL DEFAULT '',
    locked_at TEXT,
    sent_at TEXT,
    created_by_user_id INTEGER,
    updated_by_user_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    UNIQUE (draft_id, draft_version)
);

CREATE INDEX IF NOT EXISTS idx_asd_outbound_queue
    ON asd_outbound_messages(state, scheduled_at, id);
CREATE INDEX IF NOT EXISTS idx_asd_outbound_campaign
    ON asd_outbound_messages(campaign_id, state, scheduled_at, id);

CREATE TABLE IF NOT EXISTS asd_suppressions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type TEXT NOT NULL CHECK (scope_type IN ('email', 'domain')),
    value TEXT NOT NULL,
    normalized_value TEXT NOT NULL COLLATE NOCASE,
    reason TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_by_user_id INTEGER,
    created_at TEXT NOT NULL,
    deactivated_by_user_id INTEGER,
    deactivated_at TEXT,
    deactivation_reason TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_asd_suppressions_active_unique
    ON asd_suppressions(scope_type, normalized_value)
    WHERE is_active = 1;
CREATE INDEX IF NOT EXISTS idx_asd_suppressions_recent
    ON asd_suppressions(is_active, created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS asd_crm_activities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER
        REFERENCES asd_campaigns(id) ON DELETE SET NULL,
    company_id INTEGER NOT NULL
        REFERENCES asd_companies(id) ON DELETE CASCADE,
    activity_type TEXT NOT NULL
        CHECK (activity_type IN (
            'note', 'stage_change', 'assignment', 'reply', 'follow_up', 'system'
        )),
    from_stage TEXT,
    to_stage TEXT,
    note TEXT NOT NULL DEFAULT '',
    next_action_at TEXT,
    assigned_to_user_id INTEGER,
    actor_user_id INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_asd_crm_company
    ON asd_crm_activities(company_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_asd_crm_campaign
    ON asd_crm_activities(campaign_id, created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS asd_audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_user_id INTEGER,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id INTEGER,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_asd_audit_recent
    ON asd_audit_events(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_asd_audit_target
    ON asd_audit_events(target_type, target_id, created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS asd_idempotency_records (
    scope TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, idempotency_key)
);

PRAGMA user_version = 1;
