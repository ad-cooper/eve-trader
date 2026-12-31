import { html } from '../lib.js';
import { fmtISK } from '../utils.js';

const DESK_ORDER = ['hold', 'tactical', 'evergreen'];

const PARAM_GROUPS = [
  {
    id: 'line_capital',
    title: 'Line Capital Bounds (Per-Item ISK)',
    params: 'min_line_cap (floor) · max_line_cap (ceiling)',
    summary:
      'How much ISK one item (one "line") is allowed to take. min_line_cap skips tiny lines; max_line_cap stops one item from hogging the desk.',
    example:
      'Example: if max_line_cap is 1.50B ISK, a 4B ISK item is capped at 1.50B ISK even if the desk has cash left.',
  },
  {
    id: 'liquidity_flow',
    title: 'Market Depth & Share',
    params: 'vol_pct · min_daily_vol · min_turnover_m · min_history_days',
    summary:
      'Checks that the item actually trades enough to exit. vol_pct caps how much of daily volume you can take; turnover and history filter out thin or brand-new items.',
    example:
      'Example: 22% vol_pct on a 100-unit/day item means you size for at most ~22 units/day.',
  },
  {
    id: 'margin_ladder',
    title: 'Profit Floor Ladder',
    params: 'cancel_floor → live_min_margin → min_margin',
    summary:
      'Three net-margin checkpoints after fees: cancel_floor flags bad/compressed orders to pull, live_min_margin gates active order health, and min_margin gates new entries.',
    example:
      'Example: 20% entry floor means you will not start a new Hold trade unless expected net margin clears 20%.',
  },
  {
    id: 'hold_180d',
    title: 'Hold Discount & Exit Band (180d)',
    params: 'max_vwap_ratio_180d · max_live_ask_vwap180_ratio · sell_vwap180_mult',
    summary:
      'Checks whether a Hold item is still cheap vs. its 6-month average (VWAP) and sets the 180d exit anchor. These are ceilings/rules, not a live price readout.',
    example:
      'Example: max_vwap_ratio_180d ≤ 0.90 means the 30d average must be at or below 90% of the 180d average.',
  },
  {
    id: 'swing_30d',
    title: 'Short-Term Swing & Flow Gates',
    params: 'sell_vwap30_mult · sell_vwap30_cap_mult · min_spread_pct · min_dump_freq_pct',
    summary:
      'Measures whether an item moves enough for fast/swing desks: spread is the buy/sell gap, dump_freq is how often sellers dump below average, and mults set 30d exit targets.',
    example:
      'Example: 35% dump_freq means dumps show up on roughly a third of tracked days.',
  },
  {
    id: 'holding_window',
    title: 'Time Limits & Take-Profit',
    params: 'take_profit_days · take_profit_roi · max_hold_days',
    summary:
      'Sets patience vs. exit discipline: an early profit-lock rule (ROI after N days) and the longest window before a trade hits a time-stop review.',
    example:
      'Example: TP 6.0% @ 2d locks gains early; max_hold_days caps how long capital stays tied up.',
  },
];

const TOOLTIPS = {
  waterfall:
    'Desks fill in order HOLD → TACTICAL → EVERGREEN. Any cash a desk cannot spend rolls down to the next desk.',
  margin_gate_factor:
    'Global V3 multiplier applied to margin checks before comparing against a desk floor (discounts optimistic paper margins).',
  realized_profit_factor:
    'Global V3 scaling factor applied to realized profit estimates in sizing/scoring.',
  primary_separator:
    'The main rule (or live rejection count when provided) that separates this desk from the others.',
  max_vwap_ratio_180d: `${PARAM_GROUPS[3].summary} ${PARAM_GROUPS[3].example}`,
  min_dump_freq_pct: `${PARAM_GROUPS[4].summary} ${PARAM_GROUPS[4].example}`,
  min_turnover_m:
    'Minimum average daily ISK traded (in millions). Higher turnover means easier exits.',
  margin_floors: `${PARAM_GROUPS[2].summary} ${PARAM_GROUPS[2].example}`,
  line_cap_vol: `${PARAM_GROUPS[0].summary} ${PARAM_GROUPS[0].example} Also shows vol_pct (share of daily volume).`,
  pricing_anchors:
    'Reference multipliers used to set buy caps or sell targets relative to historical VWAP or live asks.',
  spread_turn_vol: `${PARAM_GROUPS[4].summary} Paired with daily volume/turnover floors.`,
  hold_tp_sell: `${PARAM_GROUPS[5].summary} ${PARAM_GROUPS[5].example}`,
  v3_cv_fade:
    'Volatility & ask-guard checks: CV measures how jumpy 14-day prices are; ask cap blocks chasing spiked asks.',
  v3_p20_disc:
    'Floor & discount checks: p20 is a low-price reference (20th percentile), and discount ratios require buying below baseline.',
  v3_dip_ask:
    'Hold dip rule against p20 plus a cap so live asks cannot sit too high above the 180d baseline.',
};

const pct = (v, d = 1) =>
  v === null || v === undefined || Number.isNaN(Number(v)) ? '—' : `${Number(v).toFixed(d)}%`;

const num = (v, d = 2) =>
  v === null || v === undefined || Number.isNaN(Number(v)) ? '—' : Number(v).toFixed(d);

function Tip({ text, children, align = 'left' }) {
  if (!text) return children;
  const alignClass =
    align === 'right'
      ? 'right-0'
      : align === 'center'
        ? 'left-1/2 -translate-x-1/2'
        : 'left-0';

  return html`
    <span class="relative inline-flex items-center group cursor-help" title=${text}>
      ${children}
      <span
        class=${`pointer-events-none opacity-0 group-hover:opacity-100 transition-opacity duration-150
                 invisible group-hover:visible z-30 absolute top-full mt-1.5 w-80 ${alignClass}
                 rounded-md bg-slate-950 border border-slate-700 px-3 py-2 text-[11px] font-sans
                 leading-relaxed text-slate-200 shadow-xl whitespace-normal`}
      >
        ${text}
      </span>
    </span>
  `;
}

function renderSeparatorBadge(label, accentClass, tooltipText) {
  return html`
    <${Tip} text=${tooltipText}>
      <span class="inline-flex items-center gap-1 text-[10px] font-mono uppercase tracking-wider px-2 py-0.5 rounded border ${accentClass}">
        <span>★ Primary Gate</span>
        <span class="text-white/90 font-semibold">${label}</span>
      </span>
    <//>
  `;
}

function renderMissingProfiles() {
  return html`
    <div class="bg-eveCard border border-eveBorder rounded-lg p-6 text-xs font-mono text-slate-400">
      Live <span class="text-white">desk_profiles</span> not yet provided to <span class="text-white">GuideTab</span>.
      Pass <span class="text-eveCyan">state.desk_profiles</span> from the dashboard state payload (no fallback profiles are bundled).
    </div>
  `;
}

export function GuideTab({ deskMetrics, deskProfiles, v3Globals, gateSeparators }) {
  const hasAllProfiles =
    deskProfiles && DESK_ORDER.every((k) => deskProfiles[k] && typeof deskProfiles[k] === 'object');

  if (!hasAllProfiles) {
    return renderMissingProfiles();
  }

  const hld = deskProfiles.hold;
  const tac = deskProfiles.tactical;
  const eg = deskProfiles.evergreen;

  const hldPricing = hld.pricing ?? {};
  const tacPricing = tac.pricing ?? {};
  const egPricing = eg.pricing ?? {};

  const hldSel = hld.selection ?? {};
  const tacSel = tac.selection ?? {};
  const egSel = eg.selection ?? {};

  const hldV3 = hld.v3 ?? {};
  const tacV3 = tac.v3 ?? {};
  const egV3 = eg.v3 ?? {};

  const allocLabel = (key, profile) => {
    const cap = deskMetrics?.[key]?.cap;
    if (cap !== undefined && cap !== null) return `${fmtISK(cap)} Allocated`;
    if (profile.ratio !== undefined && profile.ratio !== null) {
      return `${pct(profile.ratio * 100, 0)} Ratio`;
    }
    return '—';
  };

  const primaryGate = (key, fallbackText) => {
    const sep = gateSeparators?.[key];
    if (sep?.label) {
      const countTxt = sep.rejected_count != null ? ` (${sep.rejected_count} cut)` : '';
      return `${sep.label}${countTxt}`;
    }
    return fallbackText;
  };

  const marginHaircut = v3Globals?.margin_gate_factor;
  const profitFactor = v3Globals?.realized_profit_factor;

  return html`
    <div class="space-y-6">
      <div class="bg-eveCard border border-eveBorder rounded-lg p-5 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 class="text-base font-bold text-white">Live Desk Gate Hierarchy</h2>
            <${Tip} text=${TOOLTIPS.waterfall}>
              <p class="text-xs text-slate-400">
                Waterfall order is <span class="font-mono text-eveAmber">HOLD → TACTICAL → EVERGREEN</span>; unspent upstream budget cascades downstream.
              </p>
            <//>
          </div>
          <div class="flex flex-wrap gap-2 text-[11px] font-mono">
            <${Tip} text=${TOOLTIPS.margin_gate_factor} align="right">
              <span class="px-2.5 py-1 rounded bg-slate-900 border border-slate-700 text-slate-300">
                Margin Gate Factor: <strong class="text-white">${marginHaircut != null ? `${num(marginHaircut, 2)}×` : '—'}</strong>
              </span>
            <//>
            <${Tip} text=${TOOLTIPS.realized_profit_factor} align="right">
              <span class="px-2.5 py-1 rounded bg-slate-900 border border-slate-700 text-slate-300">
                Realized Profit Factor: <strong class="text-white">${profitFactor != null ? `${num(profitFactor, 2)}×` : '—'}</strong>
              </span>
            <//>
          </div>
        </div>

        <div class="overflow-x-auto">
          <table class="w-full text-xs font-mono border-collapse">
            <thead>
              <tr class="border-b border-slate-800 text-slate-400 text-left">
                <th class="py-2 pr-3">Dimension</th>
                <th class="py-2 px-3 text-eveAmber">Hold (Desk 3)</th>
                <th class="py-2 px-3 text-purple-400">Tactical (Desk 2)</th>
                <th class="py-2 pl-3 text-eveCyan">Evergreen (Desk 1)</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-800/70 text-slate-200">
              <tr>
                <td class="py-2 pr-3 text-slate-400">
                  <${Tip} text=${TOOLTIPS.primary_separator}><span>Primary Separator</span><//>
                </td>
                <td class="py-2 px-3 bg-amber-950/20">
                  <${Tip} text=${TOOLTIPS.max_vwap_ratio_180d}>
                    <strong class="text-eveAmber">${primaryGate('hold', `max_vwap_ratio_180d ≤ ${num(hld.max_vwap_ratio_180d, 2)}`)}</strong>
                  <//>
                </td>
                <td class="py-2 px-3 bg-purple-950/20">
                  <${Tip} text=${TOOLTIPS.min_dump_freq_pct}>
                    <strong class="text-purple-300">${primaryGate('tactical', `dump_freq ≥ ${pct(tac.min_dump_freq_pct)}`)}</strong>
                  <//>
                </td>
                <td class="py-2 pl-3 bg-cyan-950/20">
                  <${Tip} text=${TOOLTIPS.min_turnover_m}>
                    <strong class="text-eveCyan">${primaryGate('evergreen', `turnover ≥ ${num(eg.min_turnover_m, 0)}M/d`)}</strong>
                  <//>
                </td>
              </tr>
              <tr>
                <td class="py-2 pr-3 text-slate-400">
                  <${Tip} text=${TOOLTIPS.margin_floors}><span>Margin Floors</span><//>
                </td>
                <td class="py-2 px-3">min ${pct(hld.min_margin)} / live ${pct(hld.live_min_margin)} / cancel ${pct(hld.cancel_floor)}</td>
                <td class="py-2 px-3">min ${pct(tac.min_margin)} / live ${pct(tac.live_min_margin)} / cancel ${pct(tac.cancel_floor)}</td>
                <td class="py-2 pl-3">min ${pct(eg.min_margin)} / live ${pct(eg.live_min_margin)} / cancel ${pct(eg.cancel_floor)}</td>
              </tr>
              <tr>
                <td class="py-2 pr-3 text-slate-400">
                  <${Tip} text=${TOOLTIPS.line_cap_vol}><span>Line Cap & Vol Share</span><//>
                </td>
                <td class="py-2 px-3">${fmtISK(hld.min_line_cap)}–${fmtISK(hld.max_line_cap)} · ${pct((hld.vol_pct ?? 0) * 100, 0)}</td>
                <td class="py-2 px-3">${fmtISK(tac.min_line_cap)}–${fmtISK(tac.max_line_cap)} · ${pct((tac.vol_pct ?? 0) * 100, 0)}</td>
                <td class="py-2 pl-3">${fmtISK(eg.min_line_cap)}–${fmtISK(eg.max_line_cap)} · ${pct((eg.vol_pct ?? 0) * 100, 0)}</td>
              </tr>
              <tr>
                <td class="py-2 pr-3 text-slate-400">
                  <${Tip} text=${TOOLTIPS.pricing_anchors}><span>Pricing Anchors</span><//>
                </td>
                <td class="py-2 px-3">180d × ${num(hldPricing.sell_vwap180_mult, 2)} · ask≤${num(hldPricing.max_live_ask_vwap180_ratio, 2)}×</td>
                <td class="py-2 px-3">30d × ${num(tacPricing.sell_vwap30_mult, 3)} · p20≥${num(tacV3.p20_min_ratio, 2)}</td>
                <td class="py-2 pl-3">30d × ${num(egPricing.sell_vwap30_mult, 3)} · cap ${num(egPricing.sell_vwap30_cap_mult, 3)}×</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div class="grid grid-cols-1 md:grid-cols-3 gap-6">
        <div class="bg-eveCard border border-eveBorder p-6 rounded-lg space-y-3">
          <div class="flex items-center justify-between gap-2">
            <span class="text-xs font-mono px-2 py-0.5 rounded bg-cyan-950 text-eveCyan border border-cyan-800 font-bold uppercase">Desk 1</span>
            <span class="text-sm font-mono font-bold text-white">${allocLabel('evergreen', eg)}</span>
          </div>
          <h3 class="text-lg font-bold text-white">Evergreen Desk (Core Turnover)</h3>
          <div class="flex flex-wrap gap-1.5">
            ${renderSeparatorBadge(
              primaryGate('evergreen', `Turnover ≥ ${num(eg.min_turnover_m, 0)}M`),
              'bg-cyan-950/70 border-cyan-700 text-eveCyan',
              TOOLTIPS.min_turnover_m
            )}
            ${renderSeparatorBadge(
              `Floor ${pct(eg.min_margin)}`,
              'bg-slate-900 border-slate-700 text-slate-200',
              TOOLTIPS.margin_floors
            )}
          </div>
          <div class="border-t border-slate-800 pt-3 space-y-1.5 text-xs font-mono">
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.margin_floors}><span>Margin (Min/Live/Cancel):</span><//>
              <span class="text-eveCyan font-semibold">${pct(eg.min_margin)} / ${pct(eg.live_min_margin)} / ${pct(eg.cancel_floor)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.spread_turn_vol}><span>Spread / Turn / Vol:</span><//>
              <span class="text-slate-200">≥${pct(eg.min_spread_pct)} · ≥${num(eg.min_turnover_m, 0)}M · ≥${num(eg.min_daily_vol, 0)}/d</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.line_cap_vol}><span>Line Bounds / Vol:</span><//>
              <span class="text-slate-200">
                ${fmtISK(eg.min_line_cap)}–${fmtISK(eg.max_line_cap)} · ≤${pct((eg.vol_pct ?? 0) * 100, 0)}
              </span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.hold_tp_sell}><span>Hold / TP / Sell×30d:</span><//>
              <span class="text-slate-200">${eg.max_hold_days ?? '—'}d · TP ${pct(eg.take_profit_roi)} · ×${num(egPricing.sell_vwap30_mult, 3)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.v3_cv_fade}><span>V3 CV / Fade:</span><//>
              <span class="text-slate-200">CV ${num(egV3.evergreen_cv_14d_threshold, 2)} · ask≤${num(egV3.evergreen_max_ask_overshoot, 2)}×</span>
            </div>
          </div>
        </div>

        <div class="bg-eveCard border border-eveBorder p-6 rounded-lg space-y-3">
          <div class="flex items-center justify-between gap-2">
            <span class="text-xs font-mono px-2 py-0.5 rounded bg-purple-950 text-purple-400 border border-purple-800 font-bold uppercase">Desk 2</span>
            <span class="text-sm font-mono font-bold text-white">${allocLabel('tactical', tac)}</span>
          </div>
          <h3 class="text-lg font-bold text-white">Tactical Desk (Asymmetric Alpha)</h3>
          <div class="flex flex-wrap gap-1.5">
            ${renderSeparatorBadge(
              primaryGate('tactical', `Dump ≥ ${pct(tac.min_dump_freq_pct)}`),
              'bg-purple-950/70 border-purple-700 text-purple-300',
              TOOLTIPS.min_dump_freq_pct
            )}
            ${renderSeparatorBadge(
              `Swing ≥ ${pct(tacSel.swing_amp_min_pct)}`,
              'bg-slate-900 border-slate-700 text-slate-200',
              TOOLTIPS.pricing_anchors
            )}
          </div>
          <div class="border-t border-slate-800 pt-3 space-y-1.5 text-xs font-mono">
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.margin_floors}><span>Margin (Min/Live/Cancel):</span><//>
              <span class="text-purple-400 font-semibold">${pct(tac.min_margin)} / ${pct(tac.live_min_margin)} / ${pct(tac.cancel_floor)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.spread_turn_vol}><span>Spread / Dump / Turn:</span><//>
              <span class="text-slate-200">≥${pct(tac.min_spread_pct)} · ≥${pct(tac.min_dump_freq_pct)} · ≥${num(tac.min_turnover_m, 0)}M</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.line_cap_vol}><span>Line Cap & Vol Share:</span><//>
              <span class="text-slate-200">${fmtISK(tac.max_line_cap)} · ≤${pct((tac.vol_pct ?? 0) * 100, 0)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.hold_tp_sell}><span>Hold / TP / Sell×30d:</span><//>
              <span class="text-slate-200">${tac.max_hold_days ?? '—'}d · TP ${pct(tac.take_profit_roi)}@${tac.take_profit_days ?? '—'}d · ×${num(tacPricing.sell_vwap30_mult, 3)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.v3_p20_disc}><span>V3 p20 / Disc:</span><//>
              <span class="text-slate-200">p20≥${num(tacV3.p20_min_ratio, 2)} · disc ${num(tacV3.buy_discount_ratio, 2)} / dump ${num(tacV3.dump_buy_discount_ratio, 2)}</span>
            </div>
          </div>
        </div>

        <div class="bg-eveCard border border-eveBorder p-6 rounded-lg space-y-3">
          <div class="flex items-center justify-between gap-2">
            <span class="text-xs font-mono px-2 py-0.5 rounded bg-amber-950 text-eveAmber border border-amber-800 font-bold uppercase">Desk 3</span>
            <span class="text-sm font-mono font-bold text-white">${allocLabel('hold', hld)}</span>
          </div>
          <h3 class="text-lg font-bold text-white">Hold Desk (Swing Speculation)</h3>
          <div class="flex flex-wrap gap-1.5">
            ${renderSeparatorBadge(
              primaryGate('hold', `180d ≤ ${num(hld.max_vwap_ratio_180d, 2)}×`),
              'bg-amber-950/70 border-amber-700 text-eveAmber',
              TOOLTIPS.max_vwap_ratio_180d
            )}
            ${renderSeparatorBadge(
              `Floor ${pct(hld.min_margin)}`,
              'bg-slate-900 border-slate-700 text-slate-200',
              TOOLTIPS.margin_floors
            )}
          </div>
          <div class="border-t border-slate-800 pt-3 space-y-1.5 text-xs font-mono">
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.margin_floors}><span>Margin (Min/Live/Cancel):</span><//>
              <span class="text-eveAmber font-semibold">${pct(hld.min_margin)} / ${pct(hld.live_min_margin)} / ${pct(hld.cancel_floor)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.max_vwap_ratio_180d}><span>180d / Hist / Turn:</span><//>
              <span class="text-slate-200">≤${num(hld.max_vwap_ratio_180d, 2)} · ≥${hld.min_history_days ?? '—'}d · ≥${num(hld.min_turnover_m, 0)}M</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.line_cap_vol}><span>Line Cap & Vol Share:</span><//>
              <span class="text-slate-200">${fmtISK(hld.max_line_cap)} · ≤${pct((hld.vol_pct ?? 0) * 100, 0)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.hold_tp_sell}><span>Hold / TP / Sell×180d:</span><//>
              <span class="text-slate-200">${hld.max_hold_days ?? '—'}d · TP ${pct(hld.take_profit_roi)}@${hld.take_profit_days ?? '—'}d · ×${num(hldPricing.sell_vwap180_mult, 2)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.v3_dip_ask}><span>V3 Dip / Ask Guard:</span><//>
              <span class="text-slate-200">p20×${num(hldV3.hold_buy_p20_ratio, 2)} · ask≤${num(hldPricing.max_live_ask_vwap180_ratio, 2)}×180d</span>
            </div>
          </div>
        </div>
      </div>

      <div class="bg-eveCard border border-eveBorder rounded-lg p-5 space-y-3">
        <div>
          <h3 class="text-sm font-bold text-white">Plain-English Parameter Glossary (With Examples)</h3>
          <p class="text-xs text-slate-400">
            Related settings grouped together so min/max limits and ratios are easier to read side by side.
          </p>
        </div>
        <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3 text-xs">
          ${PARAM_GROUPS.map(
            (g) => html`
              <div key=${g.id} class="bg-slate-950/70 border border-slate-800 rounded p-3 space-y-1.5">
                <div class="font-semibold text-white">${g.title}</div>
                <div class="font-mono text-[11px] text-eveCyan break-words">${g.params}</div>
                <p class="text-slate-300 leading-relaxed">${g.summary}</p>
                <p class="text-slate-500 leading-relaxed font-mono text-[11px]">${g.example}</p>
              </div>
            `
          )}
        </div>
      </div>
    </div>
  `;
}