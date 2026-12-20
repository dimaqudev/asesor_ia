"""Simulation support: a fake Alpaca, a scripted LLM and an offline knowledge base.

Used by the unit tests and by `scripts/simulate_advisor.py`, so the whole agent (tools, middleware, order flow,
validator) can run without keys or network. They stand in for the outside world only: the code under test is the
real one.
"""
