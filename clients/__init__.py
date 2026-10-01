"""Thin HTTP clients, one per external API. They only fetch JSON — no DB,
no normalization — so they can be reused later for trading/analysis."""
