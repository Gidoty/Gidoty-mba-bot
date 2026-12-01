// What the USDT payment panel shows (components/UsdtPanel.jsx), from what GET /api/billing/crypto/status sends (our own database). Pure functions. The stages come ONLY from what the payment provider reported
// (waiting, confirming, confirmed, underpaid, expired, failed, refunded, wrong coin or network): the panel keeps no clock of its own and has no countdown (the provider's own payment page shows one). The one use of the
// clock is deciding whether a panel for an old, unfinished invoice should open again by itself after a reload.
// Run with: node --test frontend/src/lib/usdtPanel.test.js (also run by tests/test_frontend_lib.py)

export const POLL_SECONDS = 10; // the panel reads our database this often while it is open (no call to the payment provider)
export const EXPIRED_TITLE = "This invoice expired";
export const CHECK_COOLDOWN_SECONDS = 15; // the server allows one "I have sent the payment" call per customer per 15 seconds; the button waits the same time
export const NEW_INVOICE_LABEL = "Create a new invoice";
export const SENT_LABEL = "I have made the payment";
export const GO_TO_BOT_LABEL = "Go to the bot";
export const SUPPORT_LABEL = "Contact support";
export const REDIRECT_SECONDS = 5; // after a confirmed payment the page moves to the bot by itself after this long
export const WAITING_HINT = `Already sent it? Press "${SENT_LABEL}" and we check with the payment provider now.`; // under the waiting text, only while the check button shows: the stage changes only when the provider tells us
export const NEW_INVOICE_NOTE = "Only create a new invoice if you have not sent anything to this one.";
export const NOT_RECEIVED_TEXT = "We have not received your payment yet. A transfer can take a few minutes to appear. Press the button again in a minute.";
export const RESUME_HOURS = 24;

import { BINANCE_GUIDE_SUPPORT } from "../constants.js";

const ACTIVE_STAGES = ["waiting", "confirming", "underpaid"];
const BOX_STAGES = ["waiting", "confirming"]; // while a transfer is expected or on its way; gone once confirmed, and not shown for an underpaid, expired, failed, refunded or wrong-coin invoice, where the page says what to do instead

// The difference between the server's clock and this device's clock (used only for the reload rule below).
export function clockOffsetMs(serverTimeIso, clientNowMs) {
  const t = Date.parse(serverTimeIso);
  return Number.isFinite(t) ? t - clientNowMs : 0;
}

// The box that says what to pay, in words that come from the invoice's own coin (NOWPAYMENTS_PAY_CURRENCY, through the status route): the coin and network in one bold line, the exact amount when our own data has it (otherwise
// the price in USD), and the warning about other coins. `pay_coin.known` false means the server has no friendly name for the configured code, so the bare code is shown.
export function assetBox(inv) {
  const c = inv?.pay_coin;
  if (!c || !c.asset) return null;
  const heading = c.known ? `Pay with ${c.asset} on ${c.network}` : `Pay with ${c.asset}`;
  const amount = inv.pay_amount ? `Amount: ${inv.pay_amount} ${c.asset}` : inv.price_usd ? `Price: USD ${inv.price_usd}. The exact amount in ${c.asset} is shown on the payment page.` : null;
  // The minimum comes from the invoice's own price (the status route's price_usd, shown as the server formats it) and is said ONCE, here. With no price the old wording stays and no number is shown.
  const minimum = inv.price_usd ? `Make sure you send at least ${inv.price_usd} ${c.asset}. A payment below ${inv.price_usd} ${c.asset} is not credited.` : "Anything below the price is not credited.";
  const exact = `Send the amount shown on the payment page, or more. ${minimum} If your exchange takes a withdrawal fee out of the amount, add the fee so that the full amount arrives.`;
  const warning = c.known
    ? `Send only ${c.asset} on the ${c.network_short} network. ${exact} Any other coin or network, for example ${c.examples}, is not credited automatically and may be lost.`
    : `Send only ${c.asset}, exactly as the payment page shows. ${exact} Any other coin or network is not credited automatically and may be lost.`;
  return { heading, amount, warning };
}

// Money in whole cents, so "10.00" minus "2.50" is exactly 7.50 and never a float artefact. null when the text is not a plain amount.
function cents(text) {
  if (typeof text !== "string" || !/^\d+(\.\d{1,2})?$/.test(text.trim())) return null;
  const [whole, frac = ""] = text.trim().split(".");
  return Number(whole) * 100 + Number((frac + "00").slice(0, 2));
}

// What was received: the price less the shortfall, in cents, formatted with two decimals; null when either is unknown or the shortfall is larger than the price.
export function receivedUsdt(priceUsd, shortUsd) {
  const price = cents(priceUsd);
  const short = cents(shortUsd);
  if (price === null || short === null || short > price) return null;
  const paid = price - short;
  return `${Math.floor(paid / 100)}.${String(paid % 100).padStart(2, "0")}`;
}

// The one underpaid text (the panel and the answer under the check button): no top-up, no amount to pay. The "We received" sentence only when the amount is known.
export function underpaidText(priceUsd, shortUsd) {
  const price = priceUsd ? `${priceUsd} USDT price` : "price";
  const paid = receivedUsdt(priceUsd, shortUsd);
  return `You did not pay up to the ${price}, so your subscription was not started. Please contact support and quote the reference below.${paid ? ` We received ${paid} USDT.` : ""}`;
}

// The support contact the site already uses (constants.js, the Binance guide's WhatsApp number); the message carries the reference so support can find the invoice.
export function supportUrl(reference) {
  const { whatsappNumber } = BINANCE_GUIDE_SUPPORT;
  const text = `Hello Metabridge Bot Support, my USDT payment was not completed. Reference: ${reference}`;
  return `https://wa.me/${whatsappNumber}?text=${encodeURIComponent(text)}`;
}

// Moves to the bot after `seconds`. Returns the function that cancels it (called when the customer presses the button first, or when the component goes away).
export function startRedirect(go, seconds = REDIRECT_SECONDS, timers = { set: setTimeout, clear: clearTimeout }) {
  const id = timers.set(go, seconds * 1000);
  return () => timers.clear(id);
}

// The panel as it should look now, or null when there is no invoice. `status` is the body of GET /api/billing/crypto/status.
export function panelView(status) {
  const inv = status?.invoice;
  if (!inv) return null;
  const reference = inv.reference;
  const canCheck = Boolean(status.check_available);
  const base = { hint: null, showSent: false, showGoToBot: false, showSupport: false, newInvoiceNote: null, stage: inv.stage, reference, assetBox: BOX_STAGES.includes(inv.stage) ? assetBox(inv) : null, headline: "", detail: null, showNewInvoice: false, showReference: false, terminal: false };
  if (inv.stage === "confirmed") return { ...base, headline: "Payment successful", detail: "Your payment is confirmed and your subscription is active. We are taking you to the bot now.", terminal: true, showGoToBot: true };
  if (inv.stage === "wrong_coin") {
    return { ...base, headline: "Wrong coin or network", detail: `We received a payment in a different coin or network. It was not credited automatically. Contact support and quote reference ${reference}.` };
  }
  if (inv.detected_after_expiry) {
    // the provider said this payment expired, and a transfer was seen after that
    return { ...base, assetBox: null, headline: "A payment was detected after this invoice expired", detail: "Please send this reference to support so they can match it to your payment.", showReference: true, showSent: canCheck };
  }
  switch (inv.stage) {
    case "confirming":
      return { ...base, headline: "Transfer seen, confirming", showSent: false, detail: "We can see your transfer. Confirmation can take a few minutes. You do not need to do anything else." };
    case "underpaid":
      return { ...base, headline: "Payment not completed", detail: underpaidText(inv.price_usd, inv.short_usd), showReference: true, showSupport: true };
    case "failed":
      return { ...base, headline: "The payment failed", detail: "Nothing was taken from you by us. You can create a new invoice.", showReference: true, showNewInvoice: true };
    case "refunded":
      return { ...base, headline: "The payment was refunded", detail: "Please contact support with the reference below.", showReference: true, showNewInvoice: true };
    case "expired":
      return { ...base, headline: EXPIRED_TITLE, detail: "Do not send a payment to it. Create a new invoice.", showNewInvoice: true, showSent: canCheck };
    default: // waiting
      return { ...base, headline: "Waiting for your transfer", detail: "Send the payment from your wallet.", hint: canCheck ? WAITING_HINT : null, showSent: canCheck, showNewInvoice: true, newInvoiceNote: NEW_INVOICE_NOTE };
  }
}

// Whether a panel opens by itself when the page loads (the customer reloaded while paying): an invoice still being paid and made in the last RESUME_HOURS, a payment found after the provider's expiry, or a wrong-coin
// payment (that one stays until support has dealt with it).
export function shouldResume(status, nowMs, offsetMs = 0) {
  const inv = status?.invoice;
  if (!inv) return false;
  if (inv.stage === "wrong_coin" || (inv.detected_after_expiry && inv.stage !== "confirmed")) return true;
  if (!ACTIVE_STAGES.includes(inv.stage)) return false;
  const issued = Date.parse(inv.issued_at);
  return Number.isFinite(issued) && nowMs + offsetMs - issued <= RESUME_HOURS * 3_600_000;
}

// The sentence under the button after the customer pressed it. `answer` is the body of POST /api/billing/crypto/check.
export function checkMessage(answer, inv = null) {
  if (!answer) return "";
  if (answer.stage === "underpaid") return underpaidText(inv?.price_usd, answer.short_usd ?? inv?.short_usd);
  if (answer.stage === "no_payment_seen") return NOT_RECEIVED_TEXT;
  return answer.text || "";
}

export function checkErrorMessage(status, fallback) {
  if (status === 429) return "Please wait a few seconds before checking again.";
  if (status === 404) return "Checking is not available right now.";
  return fallback || "We could not check just now. Please try again in a minute.";
}
