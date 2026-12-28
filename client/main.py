"""Blackjack CLI client - connects to Temporal and plays interactively."""

import asyncio
import os
import uuid

from temporalio.client import (
    Client,
    WorkflowContinuedAsNewError,
    WorkflowFailureError,
    WorkflowQueryFailedError,
    WorkflowQueryRejectedError,
)
from temporalio.service import RPCError

from client.card_tracker import CardTracker
from client.ui.prompts import confirm_cash_out, prompt_action, prompt_bet, prompt_insurance
from client.ui.renderer import (
    LINE,
    render_error,
    render_result,
    render_session_summary,
    render_snapshot,
    render_stats_bar,
    render_welcome,
)
from shared.constants import MIN_BET, STARTING_BANKROLL, TASK_QUEUE
from worker.workflows.blackjack_hand import BlackjackHandWorkflow
from worker.workflows.blackjack_session import BlackjackSessionWorkflow

_QUERY_ERRORS = (RPCError, WorkflowQueryFailedError, WorkflowQueryRejectedError)


async def wait_for_hand(handle, timeout: float = 10.0) -> str | None:
    """Poll session until active_hand_workflow_id is set, or hand is done."""
    elapsed = 0.0
    while elapsed < timeout:
        state = await handle.query(BlackjackSessionWorkflow.get_session_state)
        wf_id = state["active_hand_workflow_id"]
        if wf_id and wf_id != "pending":
            return wf_id
        if state["waiting_for_bet"]:
            return None
        await asyncio.sleep(0.2)
        elapsed += 0.2
    return None


async def wait_for_bet_ready(handle, timeout: float = 10.0) -> dict:
    """Poll session until it's ready for next bet."""
    elapsed = 0.0
    while elapsed < timeout:
        state = await handle.query(BlackjackSessionWorkflow.get_session_state)
        if state["waiting_for_bet"] or state["session_over"]:
            return state
        await asyncio.sleep(0.2)
        elapsed += 0.2
    return await handle.query(BlackjackSessionWorkflow.get_session_state)


async def main():
    temporal_host = os.environ.get("TEMPORAL_HOST", "temporal:7233")
    print(f"Connecting to Temporal at {temporal_host}...")

    client = await Client.connect(temporal_host)
    print("Connected!")

    render_welcome()

    player_name = input("  Enter your name: ").strip()
    if not player_name:
        player_name = "Player"
    print()

    short_id = uuid.uuid4().hex[:4]
    session_id = f"casino-{player_name.lower()}-{short_id}"

    handle = await client.start_workflow(
        BlackjackSessionWorkflow.run,
        id=session_id,
        task_queue=TASK_QUEUE,
    )

    print(f"  Welcome, {player_name}! Starting bankroll: ${STARTING_BANKROLL}")
    print(f"  Session: {session_id}")
    print()

    tracker = CardTracker()
    shoe_number = None

    try:
        while True:
            state = await handle.query(BlackjackSessionWorkflow.get_session_state)

            if state["session_over"]:
                print("  Session over!")
                break

            if state["bankroll"] < MIN_BET:
                print("  You're broke! Game over.")
                break

            render_stats_bar(state, tracker.running_count, tracker.true_count)

            bet = prompt_bet(state["bankroll"], MIN_BET)
            if bet is None:
                if confirm_cash_out():
                    await handle.signal(BlackjackSessionWorkflow.cash_out)
                    break
                continue

            # Place bet
            bet_result = await handle.execute_update(
                BlackjackSessionWorkflow.place_bet,
                {"amount": bet},
            )

            if not bet_result["ok"]:
                render_error(bet_result["error"])
                continue

            # Positions repeat every hand - start fresh position tracking
            tracker.start_hand()

            # Wait for child hand workflow to start (or finish instantly)
            hand_wf_id = await wait_for_hand(handle)

            # A reshuffle happens just before the deal, so reset the count
            # before looking at this hand's cards
            state = await handle.query(BlackjackSessionWorkflow.get_session_state)
            if state["shoe_number"] != shoe_number:
                tracker.reset()
                shoe_number = state["shoe_number"]

            if hand_wf_id is None:
                # Hand already completed (blackjack / dealer blackjack)
                last = await handle.query(BlackjackSessionWorkflow.get_last_hand_result)
                if last:
                    tracker.observe_result(last)
                    render_result(last)
                continue

            hand_handle = client.get_workflow_handle(hand_wf_id)

            # Show initial deal
            snap = None
            try:
                snap = await hand_handle.query(BlackjackHandWorkflow.get_snapshot)
            except _QUERY_ERRORS as e:
                print(f"  (Could not load initial deal: {e})")

            if snap is not None:
                tracker.observe_snapshot(snap)
                render_snapshot(
                    snap, running_count=tracker.running_count, true_count=tracker.true_count
                )

            # Handle insurance phase — query, prompt, and signal are separated
            # so prompt errors don't get caught by the RPC handler.
            try:
                insurance_offered = await hand_handle.query(
                    BlackjackHandWorkflow.is_insurance_offered
                )
            except _QUERY_ERRORS as e:
                print(f"  (Insurance query error: {e})")
                insurance_offered = False

            if insurance_offered:
                try:
                    state = await handle.query(BlackjackSessionWorkflow.get_session_state)
                except _QUERY_ERRORS as e:
                    print(f"  (Could not query session state for insurance: {e})")
                    state = None

                if state is not None:
                    max_insurance = min(bet // 2, state["bankroll"])
                    player_has_bj = (
                        snap
                        and snap.get("player_hands")
                        and len(snap["player_hands"]) == 1
                        and len(snap["player_hands"][0]["cards"]) == 2
                    )
                    # Check if it's a blackjack for even money
                    is_even_money = False
                    if player_has_bj:
                        from shared.models import card_from_dict, is_blackjack

                        p_cards = [card_from_dict(c) for c in snap["player_hands"][0]["cards"]]
                        is_even_money = is_blackjack(p_cards)

                    take, amount = prompt_insurance(bet, max_insurance, is_even_money)

                    try:
                        await hand_handle.execute_update(
                            BlackjackHandWorkflow.insurance_action,
                            {"take": take, "amount": amount},
                        )
                    except RPCError as e:
                        print(f"  (Insurance action error: {e})")

            # Check if hand needs player input
            try:
                available = await hand_handle.query(BlackjackHandWorkflow.get_available_actions)
            except _QUERY_ERRORS as e:
                print(f"  (Could not query actions: {e})")
                available = []

            if not available:
                # Hand resolved without player input (blackjack)
                state = await wait_for_bet_ready(handle)
                last = await handle.query(BlackjackSessionWorkflow.get_last_hand_result)
                if last:
                    tracker.observe_result(last)
                    render_result(last)
                continue

            # Player action loop
            while available:
                # Actions must target the active hand (matters after a split)
                try:
                    hand_index = await hand_handle.query(
                        BlackjackHandWorkflow.get_active_hand_index
                    )
                except _QUERY_ERRORS:
                    hand_index = 0

                action = prompt_action(available)

                try:
                    snap = await hand_handle.execute_update(
                        BlackjackHandWorkflow.player_action,
                        {"action": action.value, "hand_index": hand_index},
                    )
                except RPCError as e:
                    render_error(f"Action failed: {e}")
                    break

                if not snap.get("hand_over", False):
                    tracker.observe_snapshot(snap)
                    render_snapshot(
                        snap, running_count=tracker.running_count, true_count=tracker.true_count
                    )

                if snap.get("hand_over", False):
                    break

                try:
                    available = await hand_handle.query(BlackjackHandWorkflow.get_available_actions)
                except _QUERY_ERRORS as e:
                    print(f"  (Could not query actions: {e})")
                    break

                if not available:
                    break

            # Show "Dealer is playing..." then result
            print()
            print(LINE)
            print("  Dealer is playing...")

            state = await wait_for_bet_ready(handle)
            last = await handle.query(BlackjackSessionWorkflow.get_last_hand_result)
            if last:
                tracker.observe_result(last)
                render_result(last)

    except KeyboardInterrupt:
        print("\n  Interrupted! Cashing out...")
        try:
            await handle.signal(BlackjackSessionWorkflow.cash_out)
        except RPCError as e:
            print(f"  (Could not signal cash out: {e})")

    # Final summary
    # Continue-as-new is not used by design, but handled defensively.
    try:
        result = await handle.result()
        render_session_summary(result, player_name, session_id)
    except (WorkflowFailureError, WorkflowContinuedAsNewError, RPCError) as e:
        print(f"\n  (Could not get session result: {e})")
        try:
            state = await handle.query(BlackjackSessionWorkflow.get_session_state)
            print(f"  Final bankroll: ${state['bankroll']}")
        except _QUERY_ERRORS:
            print("  (Could not retrieve final state)")


if __name__ == "__main__":
    asyncio.run(main())
