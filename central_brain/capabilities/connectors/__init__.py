"""Phase 11.3 connector framework: adapters fetch read-only items; one pipeline
normalizes, scrubs (secrets rejected, PII redacted), dedupes, chunks and lands
everything as drafts with provenance. Nothing is auto-confirmed."""
