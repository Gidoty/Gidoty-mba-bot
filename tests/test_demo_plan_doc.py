"""The demo plan (docs/safety/exchange_take_profit_demo_plan.md) says what the owner must do. These checks keep its run sheet and tables from drifting back to what was wrong.

PROVES: the run sheet no longer tells the owner to create a virtual environment or pip install, and names the bot's own interpreter, read-only; step 0b says a SMALLER --near fires sooner; the stop rule for `break` names 90 seconds and Ctrl+C;
every checklist row (section 4) and every measurement row (section 5) names the loop that does it; the main-loop finding (section 0a) and the EMA-entry instructions are present.
DOES NOT PROVE: that any sentence in the plan is true of Binance."""
from __future__ import annotations

import re
from pathlib import Path

PLAN = (Path(__file__).resolve().parent.parent / "docs" / "safety" / "exchange_take_profit_demo_plan.md").read_text()


def section(start: str, end: str) -> str:
    return PLAN[PLAN.index(start):PLAN.index(end)]


def rows(text: str, prefix: str) -> list[list[str]]:
    return [[c.strip() for c in ln.strip().strip("|").split(" | ")] for ln in text.splitlines() if re.match(rf"^\| {prefix}\.\d+ \| ", ln)]


def test_the_run_sheet_has_no_venv_or_pip_instruction_and_uses_the_bots_own_interpreter_read_only():
    sheet = section("## 6. Run sheet", "Results table to paste back whole")
    assert "pip install" not in sheet.replace("Do NOT run `python -m venv` or `pip install`", "")
    assert not re.search(r"^\d+\. `python -m venv", sheet, re.M)
    assert "/opt/mba-bot/.venv/bin/python" in sheet and "PYTHONDONTWRITEBYTECODE=1" in sheet and "3.11" in sheet and "outside" in sheet
    assert "isolated_demo.py:50-52" in sheet and "check_exchange_target_states.py:41-44" in sheet


def test_step_0b_says_that_a_smaller_near_fires_sooner():
    sheet = section("## 6. Run sheet", "Results table to paste back whole")
    assert "A SMALLER `--near` fires sooner" in sheet and "every 20 seconds" in sheet
    assert not re.search(r"larger `--near` fires sooner", sheet, re.I)


def test_the_break_stop_rule_names_90_seconds_and_ctrl_c_first():
    rule = section("Stop rule for `break`", "## 5. Measurements")
    assert "after 90 seconds" in rule and rule.index("Ctrl+C") < rule.index("`status`") < rule.index("`cleanup`") and "no stop rests" in rule


def test_every_checklist_and_measurement_row_names_the_loop_that_does_it():
    checklist = rows(section("## 4. Checklist", "## 5. Measurements"), "4")
    assert [r[0] for r in checklist] == [f"4.{i}" for i in range(12)]
    assert all(len(r) == 4 and r[2] for r in checklist)
    assert "main loop" in checklist[0][2]
    measurements = rows(section("## 5. Measurements", "## 6. Run sheet"), "5")
    assert [r[0] for r in measurements] == ["5.1", "5.2", "5.3", "5.4"] and all(len(r) == 4 and r[2] for r in measurements)


def test_the_main_loop_finding_and_the_ema_entry_instructions_are_in_the_plan():
    assert "## 0a. The main loop did not process the demo account" in PLAN and "trader.py:96-98" in PLAN and "notification channel not linked yet" in PLAN
    assert "### An entry the bot opens by itself (EMA signal)" in PLAN and "run `cleanup`" in PLAN


def test_deleted_orders_do_not_log_does_not_match_and_the_second_half_of_4_9_is_marked_not_testable():
    checklist = {r[0]: r for r in rows(section("## 4. Checklist", "## 5. Measurements"), "4")}
    assert "does not match" in checklist["4.9"][3] and "Deleting an order does NOT log" in checklist["4.9"][3]
    assert "exchange take-profit placed at <price> (CONTRACT_PRICE)" in checklist["4.9"][3]
    assert "not testable with the helper; offline tests only" in checklist["4.9"][3] and "refuses with the setting off" in checklist["4.9"][3]
    assert "Deleting an order does NOT log" in checklist["4.11"][3] and "id change" in checklist["4.11"][3] and "no INFO line" in checklist["4.11"][3]
    assert "the resting target does not match the plan (...)`" not in checklist["4.9"][3] and "Expect `the resting stop does not match the trade" not in checklist["4.11"][3]


def test_row_4_1_says_where_the_placement_order_is_visible_and_rows_4_3_and_4_4_use_a_larger_r_pct_and_watch():
    checklist = {r[0]: r for r in rows(section("## 4. Checklist", "## 5. Measurements"), "4")}
    assert "demo.log" in checklist["4.1"][3] and "own signal path" in checklist["4.1"][3]
    for row in ("4.3", "4.4"):
        assert "--r-pct 0.3" in checklist[row][3] and "`watch`" in checklist[row][3] and "No distance guarantees a fire" in checklist[row][3]


def test_the_weigh_figures_come_from_the_meters_per_path_counts_and_a_healthy_pass_is_four_requests_before_and_two_after_card_w():
    measurements = {r[0]: r for r in rows(section("## 5. Measurements", "## 6. Run sheet"), "5")}
    assert "must NOT be computed from these two calls" in measurements["5.1"][1] and "FOUR requests" in measurements["5.1"][1] and "TWO" in measurements["5.1"][1]
    assert "per-path counts" in measurements["5.2"][3] and "failures_by_path_and_code" in measurements["5.2"][2]


def test_the_run_sheet_uses_tmux_and_explains_the_main_loop_flag_and_the_normal_gap():
    sheet = section("## 6. Run sheet", "Results table to paste back whole")
    assert "tmux new-session -d -s demo" in sheet and "tmux send-keys -t demo C-c" in sheet
    assert "older than 90 seconds" in sheet and "about 64 seconds" in sheet and "normal" in sheet
    assert "pip install" not in sheet.replace("Do NOT run `python -m venv` or `pip install`", "")


def test_the_watch_command_is_described():
    assert "### Watching the price (`watch`)" in PLAN and "--max-minutes 30 --interval 30" in PLAN and "places no order" in PLAN


def test_row_4_5_says_binance_expires_closeposition_orders_so_a_hand_close_cannot_provoke_the_sweep():
    row = {r[0]: r for r in rows(section("## 4. Checklist", "## 5. Measurements"), "4")}["4.5"]
    text = row[3]
    assert "about 20 seconds later" in text and "Binance expires closePosition conditional orders itself when the position goes to zero" in text
    assert "cannot provoke the bot's leftover sweep" in text and "only when the sweep finds an order still resting" in text and "do NOT expect them" in text
    assert "`close_reason=externally_closed`" in text and "average of the closing fills" in text and "exactly once" in text and "within the first minute after start-up" in text
    assert "offline tests only" in text
    assert not re.search(r"Log: `leftover_cancelled", text) and not re.search(r"\d{3,}\.\d+", text)  # no expectation of the log lines, no prices
