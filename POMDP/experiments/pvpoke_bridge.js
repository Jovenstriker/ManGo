#!/usr/bin/env node
'use strict';
/*
 * PvPoke training battle, headless.  Side 0 = external player over JSON lines, side 1 = TrainingAI.
 *
 *   node pvpoke_bridge.js <pvpoke-src-dir> [--verbose]     (experiments/vs_pvpoke.py runs it)
 *
 * <pvpoke-src-dir> is the folder holding js/ and data/ (PvPoke's src). PvPoke's files are loaded
 * unmodified. What BattleInterface.js / MatchHandler.js do to the battle is reproduced here
 * (see newGame and onUpdate); their DOM and timing are not. Timers run on a virtual clock.
 * stdout: protocol only. stderr: logs (PvPoke's console.log only with --verbose).
 *
 * Instrumentation: a few public methods of the one live Battle instance (getTurnAction,
 * processAction, useMove, queueAction) and of the AI instance (decideShield, decideSwitch) are
 * wrapped to observe and to inject side 0's input at the exact point the engine reads it. The
 * wrappers call the originals unchanged. The AI's own look-ahead Battles are not touched.
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { StringDecoder } = require('string_decoder');
const { installBrowserShims, flushAjax, VirtualClock, makeRng } = require('./pvpoke_shims');

const SRC = path.resolve(process.argv[2] || '.');
const VERBOSE = process.argv.includes('--verbose');
const CP = 1500;
const CUP = 'mega';
const DEFAULT_TURN_CAP = 3000;

// ---------------------------------------------------------------- IO (synchronous, fd-level)
function sleepMs(ms) { Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms); }
function writeLine(fd, s) {
  const buf = Buffer.from(s + '\n', 'utf8');
  let off = 0;
  while (off < buf.length) {
    try { off += fs.writeSync(fd, buf, off, buf.length - off); }
    catch (e) { if (e.code === 'EAGAIN') { sleepMs(1); continue; } throw e; }
  }
}
const out = (o) => writeLine(1, JSON.stringify(o));
const logErr = (...a) => writeLine(2, a.map((x) => (typeof x === 'string' ? x : safeJSON(x))).join(' '));
function safeJSON(x) { try { return JSON.stringify(x); } catch (e) { return String(x); } }

const decoder = new StringDecoder('utf8');
const rbuf = Buffer.alloc(1 << 16);
let inText = '';
function readLine() {
  for (;;) {
    const i = inText.indexOf('\n');
    if (i >= 0) {
      const line = inText.slice(0, i); inText = inText.slice(i + 1);
      if (line.trim()) return line; else continue;
    }
    let n;
    try { n = fs.readSync(0, rbuf, 0, rbuf.length, null); }
    catch (e) { if (e.code === 'EAGAIN') { sleepMs(2); continue; } if (e.code === 'EOF') n = 0; else throw e; }
    if (n === 0) { const rest = inText.trim(); inText = ''; return rest ? rest : null; }
    inText += decoder.write(rbuf.subarray(0, n));
  }
}
class Abort { constructor(msg) { this.msg = msg; } }
function readMsg() {
  for (;;) {
    const line = readLine();
    if (line === null) process.exit(0);
    let m;
    try { m = JSON.parse(line); } catch (e) { out({ type: 'error', message: 'bad JSON: ' + e.message }); continue; }
    if (m && m.cmd === 'quit') process.exit(0);
    if (m && m.cmd === 'new' && G) throw new Abort(m); // a "new" mid-game abandons the current game
    return m;
  }
}

// ---------------------------------------------------------------- load PvPoke
console.log = console.info = console.debug = (...a) => { if (VERBOSE) logErr(...a); };
console.warn = console.error = (...a) => logErr(...a);

const clock = new VirtualClock();
installBrowserShims(SRC);
clock.install(globalThis);

const FILES = [
  'js/GameMaster.js', 'js/pokemon/Pokemon.js', 'js/pokemon/Player.js',
  'js/battle/DamageCalculator.js', 'js/battle/timeline/TimelineEvent.js', 'js/battle/timeline/TimelineAction.js',
  'js/battle/actions/ActionLogic.js', 'js/battle/Battle.js',
  'js/training/DecisionOption.js', 'js/training/TrainingAI.js',
];
for (const f of FILES) {
  const p = path.join(SRC, f);
  vm.runInThisContext(fs.readFileSync(p, 'utf8'), { filename: p });
}
const PV = vm.runInThisContext('({GameMaster, Pokemon, Player, Battle})');
const gm = PV.GameMaster.getInstance();
flushAjax(); // gamemaster + aiArchetypes.json callbacks
if (!gm.pokemonMap || !gm.pokemonMap.size) { logErr('gamemaster failed to load'); process.exit(1); }

// ---------------------------------------------------------------- game state
let G = null; // current game
let gamesStarted = 0;

function moveInfo(m) {
  if (!m) return null;
  const o = { moveId: m.moveId, name: m.name, type: m.type, power: m.power };
  if (m.energyGain > 0) Object.assign(o, { category: 'fast', energyGain: m.energyGain, cooldown: m.cooldown, turns: m.turns });
  else Object.assign(o, { category: 'charged', energy: m.energy });
  if (m.buffs) Object.assign(o, { buffs: m.buffs, buffTarget: m.buffTarget, buffApplyChance: m.buffApplyChance });
  if (m.buffsSelf) Object.assign(o, { buffsSelf: m.buffsSelf, buffsOpponent: m.buffsOpponent });
  if (m.tags && m.tags.length) o.tags = m.tags.slice();
  return o;
}

function pokeState(p) {
  const cm = p.chargedMoves.map((m) => (m ? m.moveId : null));
  while (cm.length && cm[cm.length - 1] === null) cm.pop();
  return {
    speciesId: p.speciesId, formId: p.activeFormId, hp: p.hp, maxHp: p.stats.hp, energy: p.energy,
    atkStage: p.statBuffs[0], defStage: p.statBuffs[1], cooldown: p.cooldown,
    fastMove: p.fastMove ? p.fastMove.moveId : null, chargedMoves: cm,
    chargedEnergy: cm.map((id, i) => (id ? p.chargedMoves[i].energy : null)),
    atk: p.stats.atk, def: p.stats.def, cp: p.cp, level: p.level, ivs: [p.ivs.atk, p.ivs.def, p.ivs.hp],
    shadow: p.shadowType === 'shadow',
  };
}

function snapshot() {
  const b = G.battle;
  const act = b.getPokemon();
  return {
    turn: G.stepCount, engineTurn: b.getTurns(), phase: G.phase, timeMs: clock.now,
    switchOnlyNext: G.chargedLastTurn, // the next decision turn only accepts switches (charged move just resolved)
    players: G.players.map((pl, i) => {
      const team = pl.getTeam();
      return {
        active: team.indexOf(act[i]), shields: pl.getShields(), switchTimer: pl.getSwitchTimer(),
        priority: pl.getPriority(), remaining: pl.getRemainingPokemon(), team: team.map(pokeState),
      };
    }),
    inFlight: b.getQueuedActions().map((a) => ({ actor: a.actor, type: a.type, value: a.value, engineTurn: a.turn })),
  };
}

function actionStr(a) {
  if (!a) return 'wait';
  switch (a.type) {
    case 'fast': return 'fast';
    case 'wait': return 'wait';
    case 'charged': return typeof a.value === 'number' ? 'charged' + a.value : 'charged:' + a.value;
    case 'switch': return 'switch:' + a.value;
  }
  return a.type;
}

// Turn records: one per engine step that ran in the neutral phase ("turn" below).
function addEvent(e) { (G.rec || G.pre).events.push(e); }
function addAction(a) { (G.rec || G.pre).actions.push(a); }

function startStep() {
  if (!G.tick || G.tick.started) return;
  G.tick.started = true;
  if (G.rec) flush();
  G.stepCount++;
  G.rec = { turn: G.stepCount, engineTurn: G.tick.turnsBefore, actions: G.pre.actions, events: G.pre.events };
  G.pre = { actions: [], events: [] };
}

function timelineSince() {
  const tl = G.battle.getTimeline();
  const res = [];
  for (let i = G.tlLen; i < tl.length; i++) {
    const e = tl[i];
    if (String(e.type).startsWith('tap')) continue; // display-only swipe/tap markers
    res.push({ type: e.type, name: e.name, actor: e.actor, engineTurn: e.turn, values: e.values });
  }
  G.tlLen = tl.length;
  return res;
}

function flush() {
  if (!G.rec) return;
  const r = G.rec; G.rec = null;
  out({ type: 'turn', turn: r.turn, engineTurn: r.engineTurn, actions: r.actions, events: r.events, log: timelineSince(), state: snapshot() });
}

function setPhaseNeutral() {
  if (G.phase === 'game_over') return;
  G.phase = 'neutral';
  flush();
}

// ---------------------------------------------------------------- side 0 prompts
function legalActions(poke) {
  const pl = G.players[0];
  const team = pl.getTeam();
  const legal = ['fast', 'wait'];
  poke.chargedMoves.forEach((m, i) => { if (m && poke.energy >= m.energy) legal.push('charged' + i); });
  if (pl.getSwitchTimer() === 0) team.forEach((p, k) => { if (p !== poke && p.hp > 0) legal.push('switch:' + k); });
  return legal;
}

function parseAction(s, poke) {
  if (typeof s !== 'string') return { error: 'action must be a string' };
  if (s === 'fast') return { type: 'fast', value: 0, str: s };
  if (s === 'wait') return { type: 'wait', str: s };
  let m = /^charged([0-9])$/.exec(s);
  if (m) {
    const i = +m[1], mv = poke.chargedMoves[i];
    if (!mv) return { error: 'no charged move ' + i };
    if (poke.energy < mv.energy) return { error: `not enough energy for ${mv.moveId} (${poke.energy}/${mv.energy})` };
    return { type: 'charged', value: i, str: s };
  }
  m = /^switch:([0-9])$/.exec(s);
  if (m) {
    const k = +m[1], pl = G.players[0], target = pl.getTeam()[k];
    if (!target) return { error: 'no team member ' + k };
    if (target === poke) return { error: 'already active' };
    if (target.hp <= 0) return { error: 'team member ' + k + ' has fainted' };
    if (pl.getSwitchTimer() > 0) return { error: 'switch timer running (' + pl.getSwitchTimer() + ' ms)' };
    return { type: 'switch', value: k, str: s };
  }
  return { error: 'unknown action ' + JSON.stringify(s) };
}

function askAct(poke, opponent) {
  const switchOnly = G.chargedLastTurn || opponent.hp <= 0;
  for (;;) {
    out({ type: 'act', turn: G.rec.turn, engineTurn: G.rec.engineTurn, switchOnly, legal: legalActions(poke), state: snapshot() });
    const msg = readMsg();
    const a = parseAction(msg && msg.action, poke);
    if (!a.error) return a;
    out({ type: 'error', message: a.error });
  }
}

function askShield(data) {
  const b = G.battle;
  const attacker = b.getPokemon()[1];
  const move = typeof data.move === 'number' ? attacker.chargedMoves[data.move] : attacker.extraChargedMovePool.find((m) => m.moveId === data.move);
  out({ type: 'shield', move: move ? move.moveId : String(data.move), attacker: attacker.speciesId, turn: G.stepCount, state: snapshot() });
  const msg = readMsg();
  const use = !!(msg && msg.shield);
  b.setPlayerUseShield(use);
  addAction({ actor: 0, shield: use, move: move ? move.moveId : String(data.move) });
}

function askReplace() {
  const pl = G.players[0];
  for (;;) {
    out({ type: 'replace', turn: G.stepCount, state: snapshot() });
    const msg = readMsg();
    const k = msg && msg.index;
    const t = pl.getTeam()[k];
    if (!Number.isInteger(k) || !t || t.hp <= 0) { out({ type: 'error', message: 'invalid replacement index ' + JSON.stringify(k) }); continue; }
    // Optional {"delay": ms}: answer later in game time (switch timers keep running). Must beat the 13 s auto-pick.
    const delay = Math.max(0, Math.min(12500, Math.floor(Number(msg.delay) || 0)));
    addAction({ actor: 0, replace: k, delayMs: delay });
    if (delay > 0) setTimeout(() => G.battle.queueAction(0, 'switch', k), delay);
    else G.battle.queueAction(0, 'switch', k);
    return;
  }
}

// BattleInterface.update stand-in: receives every dispatchUpdate from the Battle.
// A step "completed" when Battle.step() reached its end, which replaces its private actions array.
// The engine then sets previousTurnActions = this step's turnActions (all passed to processAction).
function noteCompletion() {
  if (!G.tick || G.tick.completed || G.battle.getActions() === G.tick.actionsBefore) return;
  G.tick.completed = true;
  startStep();
  G.chargedLastTurn = G.tick.processCalls.some((a) => a.type === 'charged');
}

function onUpdate(data) {
  const prev = G.phase;
  noteCompletion();
  G.phase = data.phase;
  if (data.phase === 'suspend_charged' && prev !== 'suspend_charged' && data.actor === 1 && G.players[0].getShields() > 0) askShield(data);
  if (data.phase === 'suspend_switch' && prev !== 'suspend_switch') {
    G.suspendActors = data.actors.slice();
    addEvent({ type: 'replace_wait', actors: data.actors.slice() });
    if (data.actors.includes(0) && G.players[0].getRemainingPokemon() > 1 &&
        !G.battle.getActions().some((a) => a.actor === 0 && a.type === 'switch')) askReplace();
  }
  if (data.phase === 'game_over' && data.result) G.result = data.result;
}

// ---------------------------------------------------------------- instrumentation
function instrument() {
  const b = G.battle, players = G.players, ai = players[1].getAI();
  const origGetTurnAction = b.getTurnAction, origProcessAction = b.processAction,
    origUseMove = b.useMove, origQueueAction = b.queueAction,
    origDecideShield = ai.decideShield, origDecideSwitch = ai.decideSwitch;

  // The engine reads side 0's input here (cooldown 0, new turn, neutral phase).
  b.getTurnAction = function (poke, opponent) {
    startStep();
    const deciding = poke.cooldown == 0 && !poke.hasActed;
    let chosen = null;
    if (deciding && poke.index === 0 && poke.hp > 0 && !b.getActions().some((a) => a.actor === 0)) {
      chosen = askAct(poke, opponent);
      if (chosen.type !== 'wait') origQueueAction.call(b, 0, chosen.type, chosen.value);
    }
    G.inDecide = true;
    let action;
    try { action = origGetTurnAction.call(this, poke, opponent); } finally { G.inDecide = false; }
    if (deciding && poke.hp > 0) {
      const rec = { actor: poke.index, action: poke.index === 0 && chosen ? chosen.str : actionStr(action) };
      const dropped = action && action.type !== 'switch' && (G.chargedLastTurn || opponent.hp <= 0);
      if (dropped) rec.dropped = true; // engine discards non-switch actions on this turn
      if (poke.index === 1 || chosen) addAction(rec);
    }
    return action;
  };

  b.processAction = function (action, poke, opponent) {
    startStep();
    if (G.tick) G.tick.processCalls.push(action);
    const wasProcessed = action.processed, valid = action.valid, faintedBefore = poke.hp <= 0;
    const fromIdx = players[poke.index].getTeam().indexOf(poke);
    const created = []; G.capture = created;
    let r;
    try { r = origProcessAction.call(this, action, poke, opponent); } finally { G.capture = null; }
    if (!wasProcessed) {
      if (!valid) addEvent({ actor: poke.index, type: 'invalid', action: actionStr(action) });
      else if (action.type === 'charged' && action.processed) {
        const mv = typeof action.value === 'number' ? poke.chargedMoves[action.value] : poke.extraChargedMovePool.find((m) => m.moveId === action.value);
        addEvent({ actor: poke.index, type: 'charged_start', move: mv ? mv.moveId : String(action.value), index: action.value });
        if (created.length) created.reduce((x, y) => (y.delay >= x.delay ? y : x)).tags.setsNeutral = true; // the 10 s (3 s instant) timer sets phase neutral
      } else if (action.type === 'switch') {
        addEvent({ actor: poke.index, type: 'switch', from: fromIdx, index: action.value, replacement: faintedBefore });
      } else if (action.type === 'wait') addEvent({ actor: poke.index, type: 'wait' });
    }
    return r;
  };

  b.useMove = function (attacker, defender, move) {
    const a0 = { hp: attacker.hp, en: attacker.energy, st: attacker.statBuffs.slice(), form: attacker.activeFormId };
    const d0 = { hp: defender.hp, en: defender.energy, st: defender.statBuffs.slice(), form: defender.activeFormId };
    const sh0 = players[defender.index].getShields();
    const tl0 = b.getTimeline().length;
    const r = origUseMove.apply(this, arguments);
    // Uncapped damage from the engine's own timeline entries (move.damage is recomputed after form changes).
    let dealt = null, blocked = null, disguise = false;
    const tl = b.getTimeline();
    for (let i = tl0; i < tl.length; i++) {
      const e = tl[i];
      if ((e.type === 'shield' || e.type === 'shieldSpecial') && e.actor === defender.index) { blocked = e.values[0]; disguise = e.type === 'shieldSpecial'; }
      else if (e.actor === attacker.index && e.name === move.name && /^(fast|charged) /.test(e.type)) dealt = e.values[0];
    }
    const ev = {
      actor: attacker.index, type: move.category === 'fast' ? 'fast' : 'charged', move: move.moveId,
      slot: players[attacker.index].getTeam().indexOf(attacker), targetSlot: players[defender.index].getTeam().indexOf(defender),
      damage: d0.hp - defender.hp, rawDamage: blocked !== null ? blocked + 1 : dealt, energy: attacker.energy - a0.en,
      shielded: players[defender.index].getShields() < sh0,
      attackerStages: attacker.statBuffs.slice(), defenderStages: defender.statBuffs.slice(),
    };
    if (ev.attackerStages[0] !== a0.st[0] || ev.attackerStages[1] !== a0.st[1] || ev.defenderStages[0] !== d0.st[0] || ev.defenderStages[1] !== d0.st[1]) ev.buffApplied = true;
    const fc = [];
    if (attacker.activeFormId !== a0.form) fc.push({ actor: attacker.index, from: a0.form, to: attacker.activeFormId });
    if (defender.activeFormId !== d0.form) fc.push({ actor: defender.index, from: d0.form, to: defender.activeFormId });
    if (fc.length) ev.formChanges = fc;
    if (disguise) ev.disguise = true; // Mimikyu-style protect: damage reduced to 1 without a shield
    addEvent(ev);
    if (defender.hp <= 0 && d0.hp > 0) addEvent({ actor: defender.index, type: 'faint', index: players[defender.index].getTeam().indexOf(defender) });
    return r;
  };

  b.queueAction = function (actor, type) {
    const r = origQueueAction.apply(this, arguments);
    if (G.phase === 'suspend_switch' && type === 'switch' &&
        G.suspendActors.every((x) => b.getActions().some((a) => a.type === 'switch' && a.actor === x))) setPhaseNeutral();
    return r;
  };

  ai.decideShield = function (attacker, defender, move) {
    const d = origDecideShield.apply(this, arguments);
    if (players[1].getShields() > 0 && !move.hasTag('instant')) addAction({ actor: 1, shield: d, move: move.moveId });
    return d;
  };

  ai.decideSwitch = function () {
    const k = origDecideSwitch.apply(this, arguments);
    if (!G.inDecide) { // replacement after a faint (not a voluntary switch)
      const forced = b.getActions().find((a) => a.actor === 1 && a.type === 'switch');
      const rec = forced ? { actor: 1, replace: forced.value, decided: k, forced: true } : { actor: 1, replace: k };
      addAction(rec);
      if (!forced) G.captureDelayFor = rec; // the next setTimeout carries the AI's wait time
    }
    return k;
  };

  clock.onCreate = (t) => {
    if (G && G.capture) G.capture.push(t);
    if (G && G.captureDelayFor) { G.captureDelayFor.delayMs = t.delay; G.captureDelayFor = null; }
    if (t.repeat && t.delay === 500) t.tags.mainLoop = true;
  };
}

// ---------------------------------------------------------------- game setup (MatchHandler + BattleInterface.init)
function makePokemon(spec, side, setupBattle) {
  if (!spec || typeof spec.speciesId !== 'string') throw new Error('bad team entry ' + safeJSON(spec));
  const id = spec.speciesId;
  if (!gm.getPokemonById(id)) throw new Error('unknown speciesId ' + id);
  const p = new PV.Pokemon(id, side, setupBattle);
  p.initialize(CP, globalThis.settings.defaultIVs); // default IVs from the gamemaster, as the team picker does
  if (Array.isArray(spec.ivs)) { p.setIV('atk', spec.ivs[0]); p.setIV('def', spec.ivs[1]); p.setIV('hp', spec.ivs[2]); }
  if (spec.level) p.setLevel(spec.level);
  if (!gm.moveMap.has(spec.fastMove)) throw new Error('unknown move ' + spec.fastMove);
  p.selectMove('fast', spec.fastMove);
  const cms = spec.chargedMoves || [];
  if (cms.length < 1 || cms.length > 2) throw new Error(id + ': give 1 or 2 charged moves');
  cms.forEach((m, i) => { if (!gm.moveMap.has(m)) throw new Error('unknown move ' + m); p.selectMove('charged', m, i); });
  if (cms.length === 1) p.selectMove('charged', 'none', 1);
  if (spec.shadowType) p.setShadowType(spec.shadowType);
  if (p.fastMove.moveId !== spec.fastMove || cms.some((m, i) => !p.chargedMoves[i] || p.chargedMoves[i].moveId !== m))
    throw new Error(id + ': moves did not stick ' + safeJSON([p.fastMove.moveId, p.chargedMoves.map((m) => m && m.moveId)]));
  return p;
}

function runGame(cmd) {
  if (!Array.isArray(cmd.teams) || cmd.teams.length !== 2) throw new Error('teams must be [[...],[...]]');
  clock.reset();
  Math.random = makeRng(cmd.seed || 0);
  gamesStarted++;

  G = { battle: null, players: null, phase: 'countdown', stepCount: 0, rec: null, pre: { actions: [], events: [] },
        tick: null, chargedLastTurn: false, suspendActors: [], tlLen: 0, result: null, inDecide: false,
        capture: null, captureDelayFor: null, turnCap: cmd.turnCap || DEFAULT_TURN_CAP };

  // Pokémon are built on a separate Battle, as the team picker on the setup page does.
  const setupBattle = new PV.Battle(); setupBattle.setCP(CP); setupBattle.setCup(CUP);
  const teams = cmd.teams.map((t, side) => {
    if (!Array.isArray(t) || t.length < 1 || t.length > 3) throw new Error('each team needs 1-3 Pokémon');
    return t.map((s) => makePokemon(s, side, setupBattle));
  });

  // MatchHandler.initBattle + startBattle (teamSelectMethod "manual", mode "single")
  const battle = new PV.Battle(); battle.setCP(CP); battle.setCup(CUP);
  const player = new PV.Player(0, false, battle); player.setRoster(teams[0]);
  const opponent = new PV.Player(1, cmd.difficulty === undefined ? 3 : cmd.difficulty, battle);
  opponent.setRoster(teams[1]);
  opponent.setRoster(teams[1]); opponent.setTeam(teams[1]);
  player.setTeam(teams[0]);
  const players = [player, opponent];
  G.battle = battle; G.players = players;

  // BattleInterface.init: CMP-tie priority (the browser alternates it every battle, side 0 first)
  const tieWinner = cmd.cmpTieWinner === 1 ? 1 : 0;
  players.forEach((p, i) => p.setPriority(i === tieWinner ? 1 : 0));
  battle.setBattleMode('emulate');
  battle.setTurns(1);
  battle.setPlayers(players);
  battle.setNewPokemon(players[0].getTeam()[0], 0, false);
  battle.setNewPokemon(players[1].getTeam()[0], 1, false);
  instrument();

  const moves = {};
  for (const p of [...teams[0], ...teams[1]]) {
    [p.fastMove, ...p.chargedMoves, ...p.fastMovePool, ...p.chargedMovePool, ...p.extraChargedMovePool].forEach((m) => { if (m) moves[m.moveId] = moveInfo(m); });
    if (p.speciesId.startsWith('morpeko')) ['AURA_WHEEL_DARK', 'AURA_WHEEL_ELECTRIC'].forEach((id) => { const m = gm.getMoveById(id); if (m) moves[id] = moveInfo(m); });
  }
  battle.emulate(onUpdate); // countdown (5 s) then the 500 ms main loop, all on the virtual clock
  out({ type: 'start', seed: cmd.seed || 0, difficulty: opponent.getAI().getLevel(), cmpTieWinner: tieWinner, moves, state: snapshot() });

  for (;;) {
    if (G.result) break;
    if (G.stepCount >= G.turnCap) { G.capped = true; break; }
    const t = clock.popNext();
    if (!t) throw new Error('engine stalled: no timers pending');
    if (t.tags.mainLoop) {
      G.tick = { turnsBefore: battle.getTurns(), started: false, processCalls: [], actionsBefore: battle.getActions() };
      clock.run(t); // Battle.step() + dispatchUpdate()
      noteCompletion();
      const started = G.tick.started;
      G.tick = null;
      if (started && (G.phase === 'neutral' || G.result)) flush();
    } else {
      clock.run(t);
      if (t.tags.setsNeutral) setPhaseNeutral();
    }
  }
  flush();
  const r0 = players[0].getRemainingPokemon(), r1 = players[1].getRemainingPokemon();
  const winner = G.capped ? 'tie' : r0 > r1 ? 0 : r1 > r0 ? 1 : 'tie';
  out({ type: 'end', winner, engineResult: G.result, reason: G.capped ? 'turn_cap' : 'faint', turns: G.stepCount, state: snapshot() });
  battle.stop();
  clock.reset();
  G = null;
}

// ---------------------------------------------------------------- main
let next = null;
for (;;) {
  let msg;
  try { msg = next || readMsg(); } catch (e) { if (e instanceof Abort) { msg = e.msg; } else throw e; }
  next = null;
  if (!msg || msg.cmd !== 'new') { out({ type: 'error', message: 'expected {"cmd":"new",...}' }); continue; }
  try { runGame(msg); }
  catch (e) {
    if (e instanceof Abort) { next = e.msg; G = null; clock.reset(); continue; }
    out({ type: 'error', message: String((e && e.stack) || e) });
    G = null; clock.reset();
  }
}
