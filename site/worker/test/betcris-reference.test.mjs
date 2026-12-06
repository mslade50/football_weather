import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const now = Date.parse('2026-10-14T12:00:00Z');
class Clock extends Date { static now() { return now; } }

function board() {
  const ctx = vm.createContext({Date: Clock, console, localStorage: {getItem: () => null, setItem: () => {}}});
  for (const file of ['discovery.js', 'app.js', 'table.js', 'drawer.js'])
    vm.runInContext(readFileSync(new URL('../../web/game-status.js', import.meta.url), 'utf8') + '\n' + readFileSync(new URL(`../../web/${file}`, import.meta.url), 'utf8').replace(/\nboot\(\);\s*$/, ''), ctx);
  ctx.game = {game_id: 'nfl:2026:6:a@h', sport: 'nfl', kickoff_utc: '2026-10-18T17:00:00Z',
    home: {name: 'Home'}, away: {name: 'Away'}, fair: {edges: [
      {book: 'betcris', market: 'total', edge_pts: 4, tier: 'edge', side: 'under', fair_line: 44},
      {book: 'kalshi', market: 'total', edge_pts: 1, tier: 'edge', side: 'under', fair_line: 44},
    ]}, odds: {betcris: {total: {line: 48, under: -110, updated_at: '2026-10-14T11:40:00Z',
      source_updated_at: '2026-10-14T11:40:00Z', expires_at: '2026-10-14T12:10:00Z',
      actionable_until: '2026-10-14T11:50:00Z'}}}};
  vm.runInContext("BOOKS=['betcris']", ctx);
  return {ctx, run: code => vm.runInContext(code, ctx)};
}

test('A BetCris price past the provider TTL shows its age and cannot be the edge', () => {
  const page = board();
  const cell = page.run("oddsTable(game)");
  assert.match(cell, /48 <span class="sub">o—\/u-110/);
  assert.match(cell, /observed 20 min ago/);
  assert.match(cell, /Reference only/);
  assert.equal(page.run("edgeAt(game,'betcris','total')"), null);
  assert.equal(page.run("bestEdge(game,'total').book"), 'kalshi');
});

test('A BetCris price inside the provider timer is still only a reference', () => {
  const page = board();
  page.run(`game.odds.betcris.total.source_updated_at = '2026-10-14T11:50:00Z';
            game.odds.betcris.total.actionable_until = '2026-10-14T12:20:00Z';`);
  const cell = page.run("oddsTable(game)");
  assert.match(cell, /48 <span class="sub">o—\/u-110/);
  assert.match(cell, /observed 10 min ago/);
  assert.match(cell, /Reference only/);
  assert.equal(page.run("edgeAt(game,'betcris','total')"), null);
  assert.equal(page.run("bestEdge(game,'total').book"), 'kalshi');
});

test('Raw odds keep last-observed evidence separate from the current total', () => {
  const page = board();
  page.ctx.game.odds.betcris.total = {open_line: 45, last_observed: {line: 48, under: -110, status: 'expired',
    updated_at: '2026-10-14T11:50:00Z', source_updated_at: '2026-10-14T10:00:00Z'}};
  const detail = page.run('oddsTable(game)');
  assert.match(detail, /— <span class="sub">o—\/u—/);
  assert.match(detail, /Last observed: U 48 -110 · expired/);
  assert.match(detail, /observed 120 min ago/);
});
