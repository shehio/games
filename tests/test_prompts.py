"""Tests for the client's input prompts."""

import pytest

from client.ui.prompts import prompt_insurance


def test_insurance_is_skipped_when_no_amount_is_possible(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("should not prompt"))
    assert prompt_insurance(bet=100, max_insurance=0, is_even_money=False) == (False, 0)


def test_even_money_is_offered_with_no_bankroll_left(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "y")
    take, _ = prompt_insurance(bet=100, max_insurance=0, is_even_money=True)
    assert take is True
