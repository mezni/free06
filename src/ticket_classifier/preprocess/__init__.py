"""Deterministic ticket preprocessing: cleaning, order ID protection, PII redaction, language."""

from ticket_classifier.preprocess.pipeline import PreprocessResult, preprocess_ticket

__all__ = ["PreprocessResult", "preprocess_ticket"]
