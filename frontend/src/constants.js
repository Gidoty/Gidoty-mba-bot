// Shared with the backend's config.SUPPORTED_PAIRS/SUPPORTED_MARKET_TYPES -
// keep in sync by hand, there's no runtime source of truth shared across
// the two apps.
export const PAIRS = ["BTC/USDT", "ETH/USDT", "BNB/USDT", "XRP/USDT"];
// Not tradeable yet - CORE isn't listed on Binance. Shown disabled in any
// pair selector; never submitted, so the backend never needs to know
// about it (see UPCOMING_PAIRS in config.py for the same note).
export const UPCOMING_PAIRS = ["CORE/USDT"];

export const MARKET_TYPES = [
  { value: "spot", label: "Spot" },
  { value: "futures", label: "Futures" },
];

// Matches the backend's CREDENTIAL_ENVIRONMENTS (schemas.py) - "unknown"
// is deliberately excluded, it's a migration-only state nobody chooses.
export const CREDENTIAL_ENVIRONMENTS = [
  { value: "testnet", label: "Testnet (practice, simulated trades, no real funds)" },
  { value: "mainnet", label: "Mainnet (real Binance account)" },
];

// Trade statuses that mean "exposure may exist / a trade is in progress",
// matching models.NON_TERMINAL_TRADE_STATUSES on the backend. "void" (an
// entry that never happened) is filtered out by the API and never shown.
export const OPEN_TRADE_STATUSES = ["pending", "protecting", "open", "closing", "attention"];

// Customer-facing wording for Trade.close_reason. Raw reason codes are
// never shown as-is.
export function closeReasonLabel(reason) {
  switch (reason) {
    case "stop_loss":
    case "stop_limit_gap":
      return "Stop-loss";
    case "exchange_stop_triggered":
      return "Stop-loss (at Binance)";
    case "protection_failed_emergency_exit":
    case "protection_unclassified_emergency_exit":
    case "quantity_unverifiable":
      return "Safety exit";
    case "protection_transient_emergency_exit":
      return "Safety exit (connection issue)";
    case "take_profit_market":
    case "take_profit_immediate":
      return "Take-profit";
    case "externally_closed":
      return "Closed on Binance";
    case "dust_unprotectable":
      return "Closed";
    default:
      return "Signal exit";
  }
}

// Every page that has a link in the app, in the order of the desktop top bar (see lib/navigation.js for the phone's bottom bar and More page). No Admin Dashboard entry yet - deliberately left out
// until that's built and real authorization exists for it.
export const NAV_ITEMS = [
  { route: "home", label: "Home" },
  { route: "positions", label: "Positions" },
  { route: "trade-history", label: "History" },
  { route: "performance", label: "Performance" },
  { route: "subscriptions", label: "Subscriptions" },
  { route: "bot-settings", label: "Bot Settings" },
  { route: "exchange-connection", label: "Exchange Connection" },
  { route: "notifications", label: "Notifications" },
  { route: "practice", label: "Testnet / Practice" },
  { route: "help", label: "Help & Guide" },
  { route: "account", label: "Account" },
];

export const LEGAL_NAV_ITEMS = [
  { route: "terms", label: "Terms of Service" },
  { route: "privacy", label: "Privacy Policy" },
  { route: "risk-disclosure", label: "Trading Risk Disclosure" },
];

// Binance connection guide (components/BinanceGuide.jsx). The production
// server IP customers must add to their Binance API key's trusted-IP list
// lives ONLY here - change it here if the infrastructure moves.
export const METABRIDGE_SERVER_IP = "77.42.30.235";

export const BINANCE_GUIDE_SUPPORT = {
  whatsappNumber: "2348124228730", // wa.me format: international digits only (+234 812 422 8730)
  whatsappDisplay: "0812 422 8730",
  email: "info@metabridgeacademy.com",
  whatsappMessage: "Hello Metabridge Bot Support, I need assistance connecting my Binance account to Metabridge Bot.",
};
