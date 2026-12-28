"""Tests for BlackjackSessionWorkflow via Temporal test environment."""

import asyncio

import pytest
import pytest_asyncio
from temporalio import activity
from temporalio.service import RPCError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from shared.constants import MIN_BET, STARTING_BANKROLL, TASK_QUEUE
from shared.models import Card, Rank, Suit, card_to_dict
from worker.activities.deck import shuffle_deck
from worker.workflows.blackjack_hand import BlackjackHandWorkflow
from worker.workflows.blackjack_session import BlackjackSessionWorkflow


@pytest_asyncio.fixture
async def env():
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


@pytest.fixture
def worker_args():
    return dict(
        task_queue=TASK_QUEUE,
        workflows=[BlackjackSessionWorkflow, BlackjackHandWorkflow],
        activities=[shuffle_deck],
    )


async def complete_hand(client, session_handle, timeout: float = 10.0):
    """Wait for the child hand workflow, send 'stand' if needed, and wait for it to resolve."""
    # Wait for active_hand_workflow_id to be set
    hand_wf_id = None
    for _ in range(100):
        state = await session_handle.query(BlackjackSessionWorkflow.get_session_state)
        if state["waiting_for_bet"] or state["session_over"]:
            return state  # Hand already resolved (e.g., blackjack)
        wf_id = state.get("active_hand_workflow_id")
        if wf_id and wf_id != "pending":
            hand_wf_id = wf_id
            break
        await asyncio.sleep(0.05)

    if hand_wf_id is None:
        # Hand resolved before we could get ID
        state = await session_handle.query(BlackjackSessionWorkflow.get_session_state)
        return state

    hand_handle = client.get_workflow_handle(hand_wf_id)

    # Handle insurance if offered (decline by default)
    for _ in range(10):
        try:
            offered = await hand_handle.query(BlackjackHandWorkflow.is_insurance_offered)
            if offered:
                await hand_handle.execute_update(
                    BlackjackHandWorkflow.insurance_action,
                    {"take": False},
                )
            break
        except RPCError:
            await asyncio.sleep(0.05)

    # Send stand to complete the hand (if it hasn't already resolved)
    for _ in range(50):
        state = await session_handle.query(BlackjackSessionWorkflow.get_session_state)
        if state["waiting_for_bet"] or state["session_over"]:
            return state
        try:
            actions = await hand_handle.query(BlackjackHandWorkflow.get_available_actions)
            if actions:
                await hand_handle.execute_update(
                    BlackjackHandWorkflow.player_action,
                    {"action": "stand", "hand_index": 0},
                )
        except RPCError:
            pass  # Hand may have already completed
        await asyncio.sleep(0.05)

    # Final state
    state = await session_handle.query(BlackjackSessionWorkflow.get_session_state)
    return state


# ---------------------------------------------------------------------------
# place_bet validations
# ---------------------------------------------------------------------------


class TestPlaceBet:
    @pytest.mark.asyncio
    async def test_valid_bet_accepted(self, env: WorkflowEnvironment, worker_args):
        async with Worker(env.client, **worker_args):
            handle = await env.client.start_workflow(
                BlackjackSessionWorkflow.run,
                id="bet-ok",
                task_queue=TASK_QUEUE,
            )
            result = await handle.execute_update(
                BlackjackSessionWorkflow.place_bet,
                {"amount": 100},
            )
            assert result["ok"] is True
            assert result["error"] is None

            state = await handle.query(BlackjackSessionWorkflow.get_session_state)
            assert state["total_wagered"] == 100

            # Complete the hand so session can proceed
            await complete_hand(env.client, handle)

            await handle.signal(BlackjackSessionWorkflow.cash_out)
            await handle.result()

    @pytest.mark.asyncio
    async def test_bet_exceeds_bankroll(self, env: WorkflowEnvironment, worker_args):
        async with Worker(env.client, **worker_args):
            handle = await env.client.start_workflow(
                BlackjackSessionWorkflow.run,
                id="bet-over",
                task_queue=TASK_QUEUE,
            )
            result = await handle.execute_update(
                BlackjackSessionWorkflow.place_bet,
                {"amount": STARTING_BANKROLL + 1},
            )
            assert result["ok"] is False
            assert "Not enough" in result["error"]

            await handle.signal(BlackjackSessionWorkflow.cash_out)
            await handle.result()

    @pytest.mark.asyncio
    async def test_bet_below_minimum(self, env: WorkflowEnvironment, worker_args):
        async with Worker(env.client, **worker_args):
            handle = await env.client.start_workflow(
                BlackjackSessionWorkflow.run,
                id="bet-low",
                task_queue=TASK_QUEUE,
            )
            result = await handle.execute_update(
                BlackjackSessionWorkflow.place_bet,
                {"amount": MIN_BET - 1},
            )
            assert result["ok"] is False
            assert "Minimum" in result["error"]

            await handle.signal(BlackjackSessionWorkflow.cash_out)
            await handle.result()

    @pytest.mark.asyncio
    async def test_bet_rejected_when_hand_in_progress(self, env: WorkflowEnvironment, worker_args):
        async with Worker(env.client, **worker_args):
            handle = await env.client.start_workflow(
                BlackjackSessionWorkflow.run,
                id="bet-dup",
                task_queue=TASK_QUEUE,
            )
            r1 = await handle.execute_update(
                BlackjackSessionWorkflow.place_bet,
                {"amount": 100},
            )
            assert r1["ok"] is True

            # Immediately try a second bet — should be rejected (hand in progress)
            r2 = await handle.execute_update(
                BlackjackSessionWorkflow.place_bet,
                {"amount": 100},
            )
            assert r2["ok"] is False
            assert "progress" in r2["error"].lower() or "already" in r2["error"].lower()

            # Complete the hand and clean up
            await complete_hand(env.client, handle)
            await handle.signal(BlackjackSessionWorkflow.cash_out)
            await handle.result()


# ---------------------------------------------------------------------------
# cash_out
# ---------------------------------------------------------------------------


class TestCashOut:
    @pytest.mark.asyncio
    async def test_cash_out_ends_session(self, env: WorkflowEnvironment, worker_args):
        async with Worker(env.client, **worker_args):
            handle = await env.client.start_workflow(
                BlackjackSessionWorkflow.run,
                id="cashout",
                task_queue=TASK_QUEUE,
            )
            await handle.signal(BlackjackSessionWorkflow.cash_out)
            summary = await handle.result()
            assert "final_bankroll" in summary
            assert summary["hands_played"] == 0
            assert summary["final_bankroll"] == STARTING_BANKROLL


# ---------------------------------------------------------------------------
# Stats tracking
# ---------------------------------------------------------------------------


class TestStatsTracking:
    @pytest.mark.asyncio
    async def test_stats_after_one_hand(self, env: WorkflowEnvironment, worker_args):
        async with Worker(env.client, **worker_args):
            handle = await env.client.start_workflow(
                BlackjackSessionWorkflow.run,
                id="stats",
                task_queue=TASK_QUEUE,
            )
            await handle.execute_update(
                BlackjackSessionWorkflow.place_bet,
                {"amount": 50},
            )
            await complete_hand(env.client, handle)

            state = await handle.query(BlackjackSessionWorkflow.get_session_state)
            assert state["hands_played"] == 1
            assert state["total_wagered"] == 50
            assert state["hands_won"] + state["hands_lost"] + state["hands_pushed"] == 1

            await handle.signal(BlackjackSessionWorkflow.cash_out)
            summary = await handle.result()
            assert summary["hands_played"] == 1
            assert summary["starting_bankroll"] == STARTING_BANKROLL

    @pytest.mark.asyncio
    async def test_bankroll_high_tracked(self, env: WorkflowEnvironment, worker_args):
        async with Worker(env.client, **worker_args):
            handle = await env.client.start_workflow(
                BlackjackSessionWorkflow.run,
                id="high",
                task_queue=TASK_QUEUE,
            )

            for _i in range(3):
                state = await handle.query(BlackjackSessionWorkflow.get_session_state)
                if state["session_over"]:
                    break
                if state["waiting_for_bet"] and state["bankroll"] >= MIN_BET:
                    await handle.execute_update(
                        BlackjackSessionWorkflow.place_bet,
                        {"amount": MIN_BET},
                    )
                    await complete_hand(env.client, handle)

            await handle.signal(BlackjackSessionWorkflow.cash_out)
            summary = await handle.result()
            assert summary["bankroll_high"] >= STARTING_BANKROLL


# ---------------------------------------------------------------------------
# Insurance wagering
# ---------------------------------------------------------------------------


class TestInsuranceWagering:
    @pytest.mark.asyncio
    async def test_total_wagered_includes_all_bets(self, env: WorkflowEnvironment, worker_args):
        """After hands, total_wagered >= sum of all bets placed (main + insurance)."""
        async with Worker(env.client, **worker_args):
            handle = await env.client.start_workflow(
                BlackjackSessionWorkflow.run,
                id="ins-wager",
                task_queue=TASK_QUEUE,
            )

            # Play a few hands, standing immediately
            for _ in range(3):
                state = await handle.query(BlackjackSessionWorkflow.get_session_state)
                if state["session_over"] or state["bankroll"] < MIN_BET:
                    break
                if state["waiting_for_bet"]:
                    r = await handle.execute_update(
                        BlackjackSessionWorkflow.place_bet,
                        {"amount": MIN_BET},
                    )
                    if not r["ok"]:
                        break
                    await complete_hand(env.client, handle)

            state = await handle.query(BlackjackSessionWorkflow.get_session_state)
            # total_wagered should be at least (hands_played * MIN_BET)
            assert state["total_wagered"] >= state["hands_played"] * MIN_BET

            await handle.signal(BlackjackSessionWorkflow.cash_out)
            summary = await handle.result()
            assert summary["total_wagered"] >= summary["hands_played"] * MIN_BET

    @pytest.mark.asyncio
    async def test_bankroll_consistency(self, env: WorkflowEnvironment, worker_args):
        """Bankroll should equal STARTING_BANKROLL + net_winnings."""
        async with Worker(env.client, **worker_args):
            handle = await env.client.start_workflow(
                BlackjackSessionWorkflow.run,
                id="bankroll-cons",
                task_queue=TASK_QUEUE,
            )

            for _ in range(3):
                state = await handle.query(BlackjackSessionWorkflow.get_session_state)
                if state["session_over"] or state["bankroll"] < MIN_BET:
                    break
                if state["waiting_for_bet"]:
                    r = await handle.execute_update(
                        BlackjackSessionWorkflow.place_bet,
                        {"amount": MIN_BET},
                    )
                    if not r["ok"]:
                        break
                    await complete_hand(env.client, handle)

            state = await handle.query(BlackjackSessionWorkflow.get_session_state)
            assert state["bankroll"] == STARTING_BANKROLL + state["net_winnings"]

            await handle.signal(BlackjackSessionWorkflow.cash_out)
            summary = await handle.result()
            assert summary["final_bankroll"] == STARTING_BANKROLL + summary["net_winnings"]


# ---------------------------------------------------------------------------
# Bankruptcy
# ---------------------------------------------------------------------------


class TestBankruptcy:
    @pytest.mark.asyncio
    async def test_session_ends_on_bankruptcy(self, env: WorkflowEnvironment, worker_args):
        """Keep betting max until bankroll < MIN_BET. Session should auto-end."""
        async with Worker(env.client, **worker_args):
            handle = await env.client.start_workflow(
                BlackjackSessionWorkflow.run,
                id="bankrupt",
                task_queue=TASK_QUEUE,
            )

            for _ in range(200):  # Safety limit
                state = await handle.query(BlackjackSessionWorkflow.get_session_state)
                if state["session_over"]:
                    break
                if state["waiting_for_bet"]:
                    bankroll = state["bankroll"]
                    if bankroll < MIN_BET:
                        break
                    bet = min(bankroll, 500)
                    r = await handle.execute_update(
                        BlackjackSessionWorkflow.place_bet,
                        {"amount": bet},
                    )
                    if not r["ok"]:
                        break
                    await complete_hand(env.client, handle)

            summary = await handle.result()
            assert summary["final_bankroll"] < MIN_BET


# ---------------------------------------------------------------------------
# Even money stats
# ---------------------------------------------------------------------------


@activity.defn(name="shuffle_deck")
async def stacked_even_money_deck() -> list[dict]:
    """Stacked shoe: player gets A+K (blackjack), dealer gets A+9 (shows ace, no BJ)."""
    stacked = [
        card_to_dict(Card(Rank.ACE, Suit.SPADES)),
        card_to_dict(Card(Rank.KING, Suit.SPADES)),
        card_to_dict(Card(Rank.ACE, Suit.HEARTS)),
        card_to_dict(Card(Rank.NINE, Suit.SPADES)),
    ]
    filler = [card_to_dict(Card(Rank.TWO, suit)) for suit in Suit] * 30
    return stacked + filler


class TestEvenMoneyStats:
    @pytest.mark.asyncio
    async def test_even_money_counted_as_win(self, env: WorkflowEnvironment):
        """An even money hand nets +bet and must be recorded as a win, not a loss."""
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[BlackjackSessionWorkflow, BlackjackHandWorkflow],
            activities=[stacked_even_money_deck],
        ):
            handle = await env.client.start_workflow(
                BlackjackSessionWorkflow.run,
                id="even-money-win",
                task_queue=TASK_QUEUE,
            )
            r = await handle.execute_update(
                BlackjackSessionWorkflow.place_bet,
                {"amount": 100},
            )
            assert r["ok"] is True

            # Wait for the child hand workflow, then take even money
            hand_wf_id = None
            for _ in range(100):
                state = await handle.query(BlackjackSessionWorkflow.get_session_state)
                wf_id = state.get("active_hand_workflow_id")
                if wf_id and wf_id != "pending":
                    hand_wf_id = wf_id
                    break
                await asyncio.sleep(0.05)
            assert hand_wf_id is not None

            hand_handle = env.client.get_workflow_handle(hand_wf_id)
            for _ in range(100):
                try:
                    if await hand_handle.query(BlackjackHandWorkflow.is_insurance_offered):
                        break
                except RPCError:
                    pass
                await asyncio.sleep(0.05)
            await hand_handle.execute_update(
                BlackjackHandWorkflow.insurance_action,
                {"take": True, "amount": 50},
            )

            # Wait for the session to process the result
            for _ in range(100):
                state = await handle.query(BlackjackSessionWorkflow.get_session_state)
                if state["waiting_for_bet"]:
                    break
                await asyncio.sleep(0.05)

            state = await handle.query(BlackjackSessionWorkflow.get_session_state)
            assert state["hands_won"] == 1
            assert state["hands_lost"] == 0
            assert state["blackjacks"] == 1
            assert state["bankroll"] == STARTING_BANKROLL + 100

            await handle.signal(BlackjackSessionWorkflow.cash_out)
            await handle.result()


# ---------------------------------------------------------------------------
# Reshuffle reporting
# ---------------------------------------------------------------------------


@activity.defn(name="shuffle_deck")
async def short_blackjack_deck() -> list[dict]:
    """80-card shoe: player gets a blackjack, then too few cards remain for a second hand."""
    stacked = [
        card_to_dict(Card(Rank.ACE, Suit.SPADES)),
        card_to_dict(Card(Rank.KING, Suit.SPADES)),
        card_to_dict(Card(Rank.NINE, Suit.HEARTS)),
        card_to_dict(Card(Rank.NINE, Suit.SPADES)),
    ]
    return stacked + [card_to_dict(Card(Rank.TWO, Suit.CLUBS))] * 76


class TestShoeNumber:
    @pytest.mark.asyncio
    async def test_shoe_number_changes_with_the_first_hand_of_a_new_shoe(
        self, env: WorkflowEnvironment
    ):
        """The client resets its count on this, before it observes the new hand's cards."""
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[BlackjackSessionWorkflow, BlackjackHandWorkflow],
            activities=[short_blackjack_deck],
        ):
            handle = await env.client.start_workflow(
                BlackjackSessionWorkflow.run,
                id="shoe-number",
                task_queue=TASK_QUEUE,
            )
            for expected in (1, 2):
                await handle.execute_update(BlackjackSessionWorkflow.place_bet, {"amount": 100})
                state = await complete_hand(env.client, handle)
                assert state["hands_played"] == expected
                assert state["shoe_number"] == expected

            await handle.signal(BlackjackSessionWorkflow.cash_out)
            await handle.result()
