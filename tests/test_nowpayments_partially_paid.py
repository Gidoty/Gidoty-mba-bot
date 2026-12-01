"""The amount rule for a crypto payment (owner decisions of 30 Nov and 1 Dec 2026): access is granted when what the customer SENT (actually_paid, before NOWPayments' fee, at face value: 1 USDT = 1 USD) is at least
99.5 percent of the price (grant_minimum_usd: 9.95 at a 10.00 price). Customers are told to pay at least the price. The invoice asks slightly more than the price in coins (10.00706448 and 10.00715 USDT were seen on live invoices for USD 10), NOWPayments takes its own fee from what it credits the owner, and the owner accepts that cost and decided to grant from 99.5 percent of the price. The invoice's own pay_amount is not the threshold. The rule is the same for status finished and partially_paid (NOWPayments labels a payment partially_paid whenever actually_paid is below pay_amount).

PROVES (fake NOWPayments, scratch SQLite): 9.95 grants and 9.949999 does not; 10.00, 10.076 and 10.00706448 grant, for both statuses; 12 and 25 grant ONE period and flag the overpayment; 9.94 is underpaid with the right
event; 9.95 of 10.076 does not trip the depeg floor (98 percent of price_amount, value 9.875) while a coin worth less does; the invoice, price, asset and parent checks still come first; a later finished notice (same
payment or another) never grants a second period and is alerted once; a short payment that is topped up grants once in total. DOES NOT PROVE: the real shape of NOWPayments' answers (unverified, as in test_nowpayments.py)."""
from __future__ import annotations

import pytest
from test_nowpayments import app, bp_state, count, customer, entitled, fake, ipn, issue, pay, record, sub_row, tg, trigger  # noqa: F401
from test_security_hardening import make_app  # noqa: F401

from mba_bot.billing import nowpayments as npay
from mba_bot.models import PaymentEvent

ASKED = 10.00706448  # what a live invoice asked for a USD 10 price (10.00715 was also seen)
PAGE = 10.076  # an illustrative, larger ask (not observed on a live invoice): it tests the depeg floor with a bigger gap between pay_amount and the price


def alerts(tg, code):
    return [m for m in tg.to_owner if npay.subs.ALERTS[code] in m]


@pytest.mark.parametrize("status", ["partially_paid", "finished"])
def test_ten_sent_of_an_invoice_asking_10_00706448_grants_one_period(app, fake, tg, status):
    with app() as c:
        cid = customer(c)
        r = pay(c, fake, cid, status=status, pay_amount=ASKED, actually_paid=10)
        assert r.json() == {"ok": True, "applied": True}
        assert entitled(cid) and sub_row(cid)[0] == "active" and bp_state()[0] == "paid" and float(bp_state()[2]) == 10.0
        assert not alerts(tg, "crypto_underpaid") and not alerts(tg, "crypto_overpaid")
        assert pay(c, fake, cid, status=status, pay_amount=ASKED, actually_paid=10, issue_row=False).json() == {"ok": True, "duplicate": True}


@pytest.mark.parametrize("status", ["partially_paid", "finished"])
@pytest.mark.parametrize("sent,grants", [(10.00, True), (10.00706448, True), (9.95, True), (9.97, True), (9.949999, False), (9.94, False), (9.90, False), (9.80, False)])
def test_the_edge_is_9_95_on_what_was_sent(app, fake, tg, status, sent, grants):
    with app() as c:
        cid = customer(c)
        r = pay(c, fake, cid, status=status, pay_amount=ASKED, actually_paid=sent)
        if grants:
            assert r.json() == {"ok": True, "applied": True} and entitled(cid)
        else:
            assert r.json() == {"ok": True, "recorded": "underpaid"} and not entitled(cid) and sub_row(cid) is None and bp_state()[0] == "underpaid"
            assert alerts(tg, "crypto_underpaid") and not alerts(tg, "crypto_rate_below_floor")


@pytest.mark.parametrize("status", ["partially_paid", "finished"])
def test_twenty_five_sent_grants_one_period_and_alerts_once_for_the_overpayment(app, fake, tg, status):
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status=status, pay_amount=25.02, actually_paid=25)
        assert entitled(cid) and bp_state()[0] == "paid"
        s = sub_row(cid)
        assert len(alerts(tg, "crypto_overpaid")) == 1
        pay(c, fake, cid, status=status, pay_amount=25.02, actually_paid=25, issue_row=False)
        assert len(alerts(tg, "crypto_overpaid")) == 1 and sub_row(cid) == s


@pytest.mark.parametrize("status", ["partially_paid", "finished"])
def test_a_coin_the_invoices_own_rate_values_below_9_80_is_held_with_one_alert(app, fake, tg, status):
    """10.00 sent, but the invoice asked 10.3 coins for USD 10: each coin is worth about 0.97 USD, so 10.00 coins are worth about 9.71. A depegged stablecoin never grants automatically."""
    with app() as c:
        cid = customer(c)
        r = pay(c, fake, cid, status=status, pay_amount=10.3, actually_paid=10.00)
        assert r.json() == {"ok": True, "recorded": "underpaid"} and not entitled(cid) and sub_row(cid) is None
        with __import__("mba_bot.db", fromlist=["session_scope"]).session_scope() as s:
            ev = s.query(PaymentEvent).one()
            assert ev.outcome == "underpaid"
        assert len(alerts(tg, "crypto_rate_below_floor")) == 1 and not alerts(tg, "crypto_underpaid")
        pay(c, fake, cid, status=status, pay_amount=10.3, actually_paid=10.00, issue_row=False)
        assert len(alerts(tg, "crypto_rate_below_floor")) == 1


def test_the_floor_is_9_80_on_the_rate(app, fake, tg):
    with app() as c:
        cid = customer(c)
        assert pay(c, fake, cid, pay_amount=10.2, actually_paid=10.00).json() == {"ok": True, "applied": True}  # exactly 9.80: grants
    with app() as c2:
        cid2 = customer(c2, "floor2@example.com")
        assert pay(c2, fake, cid2, order="mbacrypto_ref2", pid=2, pay_amount=10.21, actually_paid=10.00).json() == {"ok": True, "recorded": "underpaid"}


@pytest.mark.parametrize("over,reason", [({"order_id": "mbacrypto_other"}, None), ({"price_amount": 1}, "price_mismatch"), ({"pay_currency": "btc"}, "wrong_asset"), ({"parent_payment_id": 99}, "repeated_deposit")])
def test_the_other_checks_still_come_before_the_amount_rule(app, fake, tg, over, reason):
    with app() as c:
        cid = customer(c)
        issue(cid)
        fake.payments["5077125051"] = record("mbacrypto_ref1", "partially_paid", pay_amount=ASKED, actually_paid=10, **over)
        r = ipn(c, trigger("mbacrypto_ref1", "partially_paid"))
        assert r.status_code == 200 and not entitled(cid) and sub_row(cid) is None and bp_state()[0] == "pending"


# ---------------------------------------------------------------- after a payment was applied
def test_a_finished_notice_for_the_same_payment_after_partially_paid_grants_nothing_more_and_alerts_once(app, fake, tg):
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status="partially_paid", pay_amount=ASKED, actually_paid=10)
        end, state, n = sub_row(cid), bp_state(), count(PaymentEvent)
        r = pay(c, fake, cid, status="finished", pay_amount=ASKED, actually_paid=ASKED, issue_row=False)
        assert r.json() == {"ok": True, "duplicate": True}
        assert sub_row(cid) == end and bp_state() == state
        assert len(alerts(tg, "crypto_finished_after_short")) == 1 and not alerts(tg, "crypto_duplicate_payment")
        again = pay(c, fake, cid, status="finished", pay_amount=ASKED, actually_paid=ASKED, issue_row=False)
        assert again.json() == {"ok": True, "duplicate": True} and len(alerts(tg, "crypto_finished_after_short")) == 1
        assert count(PaymentEvent) == n + 1


def test_a_finished_payment_with_another_payment_id_for_the_same_invoice_is_not_applied_and_alerted_once(app, fake, tg):
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status="partially_paid", pid=111, pay_amount=ASKED, actually_paid=10)
        end, state = sub_row(cid), bp_state()
        r = pay(c, fake, cid, status="finished", pid=222, pay_amount=10.04, actually_paid=10.04, issue_row=False)
        assert r.json() == {"ok": True, "rejected": "already_paid"}
        assert sub_row(cid) == end and bp_state() == state and bp_state()[1] == "111"
        assert len(alerts(tg, "crypto_duplicate_payment")) == 1
        pay(c, fake, cid, status="finished", pid=222, pay_amount=10.04, actually_paid=10.04, issue_row=False)
        assert len(alerts(tg, "crypto_duplicate_payment")) == 1 and sub_row(cid) == end


def test_partially_paid_then_a_finished_top_up_grants_once_in_total(app, fake, tg):
    with app() as c:
        cid = customer(c)
        r1 = pay(c, fake, cid, status="partially_paid", pay_amount=ASKED, actually_paid=6.0)
        assert r1.json() == {"ok": True, "recorded": "underpaid"} and not entitled(cid)
        r2 = pay(c, fake, cid, status="finished", pay_amount=ASKED, actually_paid=10.0, issue_row=False)
        assert r2.json() == {"ok": True, "applied": True} and entitled(cid) and bp_state()[0] == "paid"
        end = sub_row(cid)
        r3 = pay(c, fake, cid, status="finished", pay_amount=ASKED, actually_paid=10.0, issue_row=False)
        assert r3.json() == {"ok": True, "duplicate": True} and sub_row(cid) == end


def test_a_top_up_that_keeps_the_partially_paid_label_is_judged_again(app, fake, tg):
    """NOWPayments may keep the label while actually_paid grows. The event key carries the amount, so the new amount is a new event, not a replay."""
    with app() as c:
        cid = customer(c)
        assert pay(c, fake, cid, status="partially_paid", pay_amount=ASKED, actually_paid=6.0).json() == {"ok": True, "recorded": "underpaid"}
        assert pay(c, fake, cid, status="partially_paid", pay_amount=ASKED, actually_paid=6.0, issue_row=False).json() == {"ok": True, "duplicate": True}
        assert pay(c, fake, cid, status="partially_paid", pay_amount=ASKED, actually_paid=9.94, issue_row=False).json() == {"ok": True, "recorded": "underpaid"}
        r = pay(c, fake, cid, status="partially_paid", pay_amount=ASKED, actually_paid=9.95, issue_row=False)
        assert r.json() == {"ok": True, "applied": True} and entitled(cid)


def test_the_tolerance_setting_is_gone(app, fake, tg):
    """NOWPAYMENTS_UNDERPAY_TOLERANCE_PCT no longer exists, so no value of it can loosen the rule."""
    with app(NOWPAYMENTS_UNDERPAY_TOLERANCE_PCT="10") as c:
        cid = customer(c)
        assert pay(c, fake, cid, status="finished", pay_amount=10.0, actually_paid=9.5).json() == {"ok": True, "recorded": "underpaid"} and not entitled(cid)


# ---------------------------------------------------------------- the 1 Dec 2026 rule: 99.5 percent of the price, and what NOWPayments adds to an invoice
def test_the_grant_minimum_is_one_helper_with_no_setting():
    from decimal import Decimal

    assert npay.grant_minimum_usd(Decimal("10.00")) == Decimal("9.950000")
    assert npay.grant_minimum_usd(Decimal("12.34")) == Decimal("12.278300")
    assert npay.rate_floor_usd(Decimal("10")) == Decimal("9.80")
    import inspect

    from mba_bot.billing import crypto_status

    assert "0.995" not in inspect.getsource(crypto_status) and "9.95" not in inspect.getsource(crypto_status), "the status route has no second copy of the number"
    from mba_bot.config import Settings

    assert not [f for f in Settings.__dataclass_fields__ if "tolerance" in f or "grant" in f]


@pytest.mark.parametrize("status", ["partially_paid", "finished"])
def test_ten_sent_of_an_invoice_asking_10_076_grants_and_the_floor_is_not_tripped(app, fake, tg, status):
    with app() as c:
        cid = customer(c)
        r = pay(c, fake, cid, status=status, pay_amount=PAGE, actually_paid=10.00)
        assert r.json() == {"ok": True, "applied": True} and entitled(cid) and bp_state()[0] == "paid"
        assert not alerts(tg, "crypto_rate_below_floor") and not alerts(tg, "crypto_underpaid")


@pytest.mark.parametrize("status", ["partially_paid", "finished"])
def test_9_95_of_an_invoice_asking_10_076_grants_and_is_worth_9_875_at_the_rate(app, fake, tg, status):
    with app() as c:
        cid = customer(c)
        r = pay(c, fake, cid, status=status, pay_amount=PAGE, actually_paid=9.95)   # value 10 x 9.95 / 10.076 = 9.875, above the floor of 9.80
        assert r.json() == {"ok": True, "applied": True} and entitled(cid) and not alerts(tg, "crypto_rate_below_floor")


@pytest.mark.parametrize("status", ["partially_paid", "finished"])
def test_9_94_is_underpaid_with_the_right_event_and_alert(app, fake, tg, status):
    from mba_bot.db import session_scope

    with app() as c:
        cid = customer(c)
        r = pay(c, fake, cid, status=status, pay_amount=PAGE, actually_paid=9.94)
        assert r.json() == {"ok": True, "recorded": "underpaid"} and not entitled(cid) and sub_row(cid) is None and bp_state()[0] == "underpaid"
        with session_scope() as s:
            ev = s.query(PaymentEvent).one()
            assert ev.outcome == "underpaid" and ev.amount == 994          # the amount sent, in cents
        assert len(alerts(tg, "crypto_underpaid")) == 1 and not alerts(tg, "crypto_rate_below_floor")


@pytest.mark.parametrize("status", ["partially_paid", "finished"])
def test_twelve_sent_grants_one_period_with_the_overpaid_flag(app, fake, tg, status):
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status=status, pay_amount=12.08, actually_paid=12)
        assert entitled(cid) and bp_state()[0] == "paid" and float(bp_state()[2]) == 12.0
        assert len(alerts(tg, "crypto_overpaid")) == 1
        end = sub_row(cid)
        pay(c, fake, cid, status=status, pay_amount=12.08, actually_paid=12, issue_row=False)
        assert sub_row(cid) == end and len(alerts(tg, "crypto_overpaid")) == 1


@pytest.mark.parametrize("sent", [10.00, 10.076, 9.95, 9.949999, 9.94, 12.0])
def test_finished_and_partially_paid_give_the_same_verdict_for_the_same_amount(app, fake, tg, sent):
    verdicts = []
    for i, status in enumerate(("finished", "partially_paid")):
        with app() as c:
            cid = customer(c, f"same{i}@example.com")
            verdicts.append(pay(c, fake, cid, order=f"mbacrypto_same{i}", pid=300 + i, status=status, pay_amount=PAGE, actually_paid=sent).json())
    assert verdicts[0] == verdicts[1]


def test_the_judge_is_pure_and_the_same_for_every_status_and_every_account():
    from decimal import Decimal
    from types import SimpleNamespace

    settings = SimpleNamespace(nowpayments_pay_currency="usdtbsc")
    bp = SimpleNamespace(reference="r", amount_minor=1000)
    for sent, kind in ((Decimal("9.95"), "apply"), (Decimal("9.949999"), "underpaid"), (Decimal("10.076"), "apply")):
        out = {}
        for status in ("finished", "partially_paid"):
            p = npay.Payment("1", status, "r", Decimal("10"), "usd", "usdtbsc", Decimal("10.076"), sent, None)
            out[status] = npay.judge(p, bp, settings)
        a, b = out["finished"], out["partially_paid"]
        assert (a.kind, a.usd_value, a.overpaid) == (b.kind, b.usd_value, b.overpaid) and a.kind == kind, sent
