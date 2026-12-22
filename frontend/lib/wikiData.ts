// Wiki types and category labels. The terms themselves come from the backend (wiki_service.py).

// ── Types ──

export interface WikiTerm {
  /** URL-safe unique identifier (e.g. "moving-average-convergence-divergence") */
  slug: string;
  /** Display name (e.g. "MACD (Moving Average Convergence Divergence)") */
  term: string;
  /** Category key matching WikiCategory.key */
  category: string;
  /** 3-5 sentence detailed explanation */
  definition: string;
  /** Slugs of related terms for cross-linking */
  related: string[];
}

export interface WikiCategory {
  key: string;
  label: string;
  /** Single-char emoji or short descriptor for the category icon */
  icon: string;
}

// ── Categories (26) ──

export const CATEGORIES: WikiCategory[] = [
  { key: "indices",      label: "Market Indices & Benchmarks",   icon: "📊" },
  { key: "technicals",   label: "Technical Indicators",           icon: "📈" },
  { key: "valuation",    label: "Valuation Models",               icon: "💰" },
  { key: "ratios",       label: "Fundamental Financial Ratios",   icon: "📋" },
  { key: "risk",         label: "Risk Metrics",                   icon: "⚠️" },
  { key: "options",      label: "Options & Implied Volatility",   icon: "🔮" },
  { key: "macro",        label: "Macroeconomic Indicators",       icon: "🌍" },
  { key: "yieldcurve",   label: "Yield Curve & Fixed Income",     icon: "📉" },
  { key: "centralbanks", label: "Central Banks & Monetary Policy",icon: "🏦" },
  { key: "fx",           label: "Foreign Exchange (FX)",          icon: "💱" },
  { key: "portfolio",    label: "Portfolio Theory & Analytics",   icon: "🎯" },
  { key: "research",     label: "Research Strategies",            icon: "🔬" },
  { key: "sectors",      label: "Sector & Industry Analysis",     icon: "🏭" },
  { key: "screening",    label: "Screening & Signals",            icon: "🔍" },
  { key: "esg",          label: "ESG & Fraud Detection",          icon: "🛡️" },
  { key: "snowflake",    label: "Snowflake Composite Score",      icon: "❄️" },
  { key: "dashboard",    label: "Dashboard & Market Breadth",     icon: "🖥️" },
  { key: "regime",       label: "Macro Regime Classification",    icon: "🔄" },
  { key: "credit",       label: "Financial Conditions & Credit",  icon: "💳" },
  { key: "sovereign",    label: "Sovereign & Country Risk",       icon: "🏛️" },
  { key: "econlab",      label: "Econometric Lab",                icon: "🧪" },
  { key: "atlas",        label: "Atlas (Global Macro Map)",       icon: "🗺️" },
  { key: "calendar",     label: "Economic Calendar",              icon: "📅" },
  { key: "treemap",      label: "Treemap Visualization",          icon: "🗂️" },
  { key: "stress",       label: "Risk Stress Testing & Monte Carlo", icon: "💥" },
  { key: "misc",         label: "Misc / Infrastructure",          icon: "⚙️" },
];
