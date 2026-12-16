"use client";

import Link from "next/link";
import { CalibrationChart } from "@/components/CalibrationChart";
import { ResultBadge } from "@/components/PickList";
import { SortableTable, type Column } from "@/components/SortableTable";
import { Card, Empty, PageState, SectionTitle, Tile } from "@/components/ui";
import { useApi } from "@/lib/api";
import { american, num, pct, shortDate, signed } from "@/lib/format";
import type { BacktestReport, Pick, PicksPayload } from "@/lib/types";

const columns: Column<Pick>[] = [
  { key: "date", header: "Date", sort: (p) => p.date, render: (p) => shortDate(p.date) },
  {
    key: "label",
    header: "Pick",
    sort: (p) => p.label,
    render: (p) => (
      <>
        {p.player_id ? (
          <Link href={`/players/${p.player_id}`} className="font-medium text-primary hover:underline">
            {p.label}
          </Link>
        ) : (
          <span className="font-medium text-primary">{p.label}</span>
        )}
        {p.lean && (
          <span title="Not a bet: the model's disagreement with the line, graded but not staked" className="ml-2 whitespace-nowrap rounded-full border px-1.5 py-0.5 text-[11px] font-medium text-secondary">
            lean
          </span>
        )}
      </>
    ),
  },
  { key: "matchup", header: "Game", render: (p) => <Link href={`/games/${p.game_id}`} className="hover:underline">{p.matchup}</Link> },
  { key: "odds", header: "Price", align: "right", sort: (p) => p.odds, render: (p) => american(p.odds) },
  { key: "edge", header: "Edge", align: "right", sort: (p) => p.edge, render: (p) => (p.edge == null ? "—" : signed(p.edge * 100)) },
  { key: "stake", header: "Stake", align: "right", sort: (p) => p.stake, render: (p) => (p.lean ? "—" : p.stake == null ? "—" : `${(p.stake * 100).toFixed(1)}u`) },
  { key: "result", header: "Result", sort: (p) => p.result ?? "", render: (p) => <ResultBadge result={p.result} /> },
  { key: "actual", header: "Actual", align: "right", sort: (p) => p.actual, render: (p) => (p.actual == null ? "" : num(p.actual, 0)) },
  { key: "pnl", header: "Units", align: "right", sort: (p) => p.pnl, render: (p) => (p.pnl == null || p.lean ? "" : signed(p.pnl * 100, 2)) },
  { key: "clv", header: "CLV", align: "right", title: "Closing-line value, in probability points", sort: (p) => p.clv, render: (p) => (p.clv == null ? "" : signed(p.clv * 100)) },
];

type Record3 = { w: number; l: number; p: number; units: number };

/** Win-loss(-push) and flat units for settled picks; voids and open picks don't count. */
function tally(ps: Pick[]): Record3 {
  const r = { w: 0, l: 0, p: 0, units: 0 };
  for (const x of ps) {
    if (x.result === "won") r.w++;
    else if (x.result === "lost") r.l++;
    else if (x.result === "push") r.p++;
    else continue;
    r.units += x.lean ? (x.result === "won" ? (x.odds ?? 1.909) - 1 : x.result === "lost" ? -1 : 0) : (x.pnl ?? 0) * 100;
  }
  return r;
}

const wl = (r: Record3) => `${r.w}-${r.l}${r.p ? `-${r.p}` : ""}`;

/** A record that is still growing: the season, plus how its latest graded day went. */
function LiveTile({ label, picks, clv }: { label: string; picks: Pick[]; clv?: number | null }) {
  const all = tally(picks);
  const graded = picks.filter((p) => p.result && p.result !== "void");
  const last = graded.reduce((d, p) => (p.date > d ? p.date : d), "");
  const day = tally(graded.filter((p) => p.date === last));
  const open = picks.filter((p) => !p.result).length;
  return (
    <Tile
      label={label}
      value={all.w + all.l + all.p ? wl(all) : "—"}
      hint={
        <>
          {last && (
            <span className="font-medium text-primary">
              {shortDate(last)}: {wl(day)}
            </span>
          )}
          {last && " · "}
          {signed(all.units, 1)} units
          {clv != null && ` · CLV ${signed(clv * 100)} pts`}
          {open > 0 && ` · ${open} open`}
        </>
      }
    />
  );
}

/** How the game model in use has done on the games it has predicted live. */
function GameModelAccuracy() {
  const { data: report } = useApi<BacktestReport>("/game-model");
  if (!report) return null;

  return (
    <section className="mt-10">
      <SectionTitle hint="The live game-winner model, graded on the games it predicted before tip.">
        Game model accuracy
      </SectionTitle>
      {report.n === 0 ? (
        <Card className="border-dashed px-4 py-3 text-sm text-secondary">
          Nothing graded yet. The first regular-season games are scored the day after they are played.
        </Card>
      ) : (
        <>
          <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
            <Tile label="Games scored" value={report.n} />
            <Tile label="Winner accuracy" value={pct(report.winner_accuracy, 1)} hint="picked the eventual winner" />
            <Tile label="Brier score" value={num(report.mean_brier, 3)} hint="lower is better; 0.25 is a coin flip" />
            <Tile label="Log-loss" value={num(report.mean_log_loss, 3)} hint="lower is better" />
          </div>
          <Card className="p-5">
            <h3 className="text-sm font-medium text-primary">Calibration</h3>
            <p className="mb-4 mt-0.5 text-xs text-secondary">
              When the model says 70%, does the home team win about 70% of the time?
            </p>
            <CalibrationChart bins={report.calibration} />
          </Card>
        </>
      )}
    </section>
  );
}

export default function PicksPage() {
  const { data, error, loading } = useApi<PicksPayload>("/picks");
  if (!data) return <PageState loading={loading} error={error} />;
  const { props, games, spreads, picks } = data;
  const settled = props.n_bets + games.n_bets + spreads.n_bets;
  // A spread pick carries its line; a moneyline pick doesn't.
  const spreadPicks = picks.filter((p) => p.kind === "game" && p.line != null);
  const leans = picks.filter((p) => p.lean);
  const lastPropBet = picks.filter((p) => p.kind === "prop" && !p.lean).reduce((d, p) => (p.date > d ? p.date : d), "");

  return (
    <div>
      <h1 className="text-2xl font-semibold tracking-tight text-primary">Picks</h1>
      <p className="mt-1 max-w-2xl text-sm text-secondary">
        Spread picks and prop leans, updated every morning once last night&apos;s games are graded.
      </p>

      {picks.length === 0 ? (
        <div className="mt-6">
          <Empty title="No picks recorded yet">
            The first picks are made on opening night. Each player&apos;s first five games with his team are priced but
            not bet, so prop picks start a little later.
          </Empty>
        </div>
      ) : (
        <>
          <div className="my-6 grid grid-cols-1 gap-3 sm:grid-cols-2">
            <LiveTile label="Spread picks" picks={spreadPicks} clv={spreads.avg_clv} />
            <LiveTile label="Prop leans · not bets" picks={leans} />
          </div>
          <SectionTitle>History{settled ? "" : " (none settled yet)"}</SectionTitle>
          <Card className="p-2">
            <SortableTable rows={picks} columns={columns} rowKey={(p) => `${p.game_id}-${p.label}`} initialSort={{ key: "date", dir: "desc" }} pageSize={25} />
          </Card>
        </>
      )}

      {picks.length > 0 && (
        <details className="group mt-10">
          <summary className="cursor-pointer text-sm font-medium text-secondary hover:text-primary">
            Retired records and model checks
          </summary>
          <div className="mt-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
            <Tile label="Prop bets" value={`${props.wins}-${props.losses}${props.pushes ? `-${props.pushes}` : ""}`} hint={`${signed(props.units)} units · none since ${lastPropBet ? shortDate(lastPropBet) : "—"}`} />
            <Tile
              label="Prop closing-line value"
              value={props.avg_clv == null ? "—" : `${signed(props.avg_clv * 100)} pts`}
              hint={props.clv_positive_rate == null ? "no closing prices" : `beat the close ${pct(props.clv_positive_rate)} of the time`}
            />
            <Tile label="Moneyline picks" value={games.n_bets} hint={games.n_bets ? `won ${pct(games.win_rate)} · ROI ${pct(games.roi, 1)} · ended Nov 27` : "none settled"} />
            <Tile
              label="Single-stat guidance"
              value={props.guide ? pct(props.guide.hits / props.guide.calls) : "—"}
              hint={props.guide ? `${props.guide.hits} of ${props.guide.calls} calls; the bar is ${pct(props.guide.target)}` : "graded after each game"}
            />
          </div>
          {props.markets.length > 0 && (
            <div className="tnum mt-4 space-y-1 text-sm text-secondary">
              <p>Every prop line priced, bet or not. Brier score, lower is better; bets lean on the model only as far as it beats the market.</p>
              {props.markets.map((m) => (
                <p key={m.market}>
                  <span className="font-medium text-primary">{m.label}</span> · {m.n} lines · model{" "}
                  <span className="font-medium text-primary">{num(m.brier_model, 4)}</span>, market{" "}
                  <span className="font-medium text-primary">{num(m.brier_market, 4)}</span> · trust{" "}
                  <span className="font-medium text-primary">{pct(m.trust.model_weight)}</span>
                  {m.trust.learned ? "" : m.trust.borrowed ? " (borrowed until 300 lines)" : " (starting share)"}
                </p>
              ))}
            </div>
          )}
          <GameModelAccuracy />
        </details>
      )}
    </div>
  );
}
