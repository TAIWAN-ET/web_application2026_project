#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bc_experiments.py — BC/1.0 AI 對戰實驗（純演算法，不呼叫任何 LLM）

匯入同資料夾的 bc.py，直接使用它的 AI 類別（LLM 固定為 off），在本機「模擬伺服器」中
依照 BC/1.0 的遊戲規則對局：伺服器隨機排定喊數順序、每回合輪到下一位存活者喊數、
所有其他存活者誠實回報、TURN_RESULT 廣播給每一位 AI、4A 出局、依規範第 14 節排名。
因為不經過 TCP，幾千局只要幾分鐘；網路層的正確性另由 bc_test.py／bc_selftest.py 驗證，
另外也可用 `network` 實驗跑真正的 `bc.py server --bots` 對局作交叉驗證。

用法：
  python bc_experiments.py all                     # 跑全部模擬實驗（預設局數）
  python bc_experiments.py solo --n 5040           # 單一對手解題：全部 5040 個秘密
  python bc_experiments.py timelimit               # 不同喊數時限對解題次數與思考時間的影響
  python bc_experiments.py duel --games 400        # 2 人對戰：目前版本 vs 各種策略
  python bc_experiments.py seats --games 300       # 2–6 人純目前版本：喊數順序（座位）的影響
  python bc_experiments.py mixed --games 300       # 4 人混合策略局
  python bc_experiments.py network --games 100     # 真正的網路對局（bc.py server --bots），統計逾時與結束原因
  共同選項：--seed 1（亂數種子）、--jobs 4（平行行程數）、--out experiments（結果目錄）

結果會印在螢幕上，並寫入 <out>/<實驗名>.json 與 <out>/report.md。
只使用 Python 3.10 以上的標準函式庫。
"""
import argparse
import glob
import itertools
import json
import math
import multiprocessing as mp
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import bc  # noqa: E402

ALL = bc.ALL_NUMBERS


# ===========================================================================
# 策略：全部繼承 bc.AI，只覆寫 choose()；回報、候選更新、危險偵測沿用 bc.py
# ===========================================================================
def ai_args():
    return SimpleNamespace(llm="off", llm_base_url="http://localhost", llm_model="-", llm_key_env="",
                           llm_temperature=0.2, quiet=True, llm_source="experiment", llm_timeout=1)


class Current(bc.AI):
    """bc.py 目前版本（開局表＋候選與非候選限時 most-parts＋危險模式），LLM 關閉。"""
    label = "目前版本"

    def target(self, alive):
        opp = [p for p in alive if p != self.me and self.cands.get(p)]
        if not opp:
            return None, opp
        return min(opp, key=lambda p: (len(self.cands[p]), p)), opp

    def budget(self):
        return max(0.15, min(2.0, self.guess_timeout * 0.3))


class NoBook(Current):
    """目前版本但不用開局表（第二手也用限時搜尋）。"""
    label = "無開局表"

    def choose(self, alive):
        start = time.monotonic()
        t, opp = self.target(alive)
        if t is None:
            return random.choice(ALL)
        S, H = self.cands[t], self.hist[t]
        if len(S) <= 2:
            return S[0]
        if not H:
            return random.choice(ALL)
        return bc.best_guess(S, start + self.budget(), candidates_only=len(self.mine) <= 2)


class NoDanger(Current):
    """目前版本但沒有危險模式（自己快被猜中時也照常搜尋非候選）。"""
    label = "無危險模式"

    def choose(self, alive):
        start = time.monotonic()
        t, opp = self.target(alive)
        if t is None:
            return random.choice(ALL)
        S, H = self.cands[t], self.hist[t]
        if len(S) <= 2:
            return S[0]
        if not H:
            return random.choice(ALL)
        if len(H) == 1:
            return bc.book_move(*H[0])
        return bc.best_guess(S, start + self.budget())


class V1(Current):
    """第一版：只在目標候選中抽樣 150 個，挑分組最多者（README 7.2 的對照組）。"""
    label = "第一版"

    def choose(self, alive):
        t, opp = self.target(alive)
        if t is None:
            return random.choice(ALL)
        S, H = self.cands[t], self.hist[t]
        if len(S) <= 2:
            return S[0]
        if not H:
            return random.choice(ALL)
        pool = S if len(S) <= 150 else random.sample(S, 150)
        best = max(pool, key=lambda g: bc.partition_stats(g, S, 600)[0])
        return best


class RandomCand(Current):
    """隨機候選：從目標的候選集合中隨機挑一個（最基本的「合理」策略）。"""
    label = "隨機候選"

    def choose(self, alive):
        t, opp = self.target(alive)
        if t is None:
            return random.choice(ALL)
        return random.choice(self.cands[t])


class FirstCand(Current):
    """字典序第一個候選（常見的簡易寫法，完全可預測）。"""
    label = "第一個候選"

    def choose(self, alive):
        t, opp = self.target(alive)
        if t is None:
            return random.choice(ALL)
        return min(self.cands[t])


class InfoSum(Current):
    """總資訊量：挑讓「所有存活對手」分組數加總最多的喊數（同時縮小所有人），
    任一對手只剩 1–2 個候選時才直接喊。"""
    label = "總資訊量"

    def choose(self, alive):
        start = time.monotonic()
        deadline = start + self.budget()
        t, opp = self.target(alive)
        if t is None:
            return random.choice(ALL)
        if len(self.cands[t]) <= 2:
            return self.cands[t][0]
        if all(not self.hist[p] for p in opp):
            return random.choice(ALL)
        samples = {p: (self.cands[p] if len(self.cands[p]) <= 300 else random.sample(self.cands[p], 300))
                   for p in opp}
        cand_union = set().union(*(set(self.cands[p]) for p in opp))
        pool = list(itertools.chain(random.sample(self.cands[t], min(200, len(self.cands[t]))),
                                    random.sample(ALL, len(ALL))))
        best, best_key = None, None
        for i, g in enumerate(pool):
            if i >= 20 and time.monotonic() > deadline:
                break
            parts = 0
            for p in opp:
                parts += len({bc.fast_score(g, s) for s in samples[p]})
            key = (parts, g in cand_union)
            if best_key is None or key > best_key:
                best, best_key = g, key
        return best


STRATEGIES = {"current": Current, "nobook": NoBook, "nodanger": NoDanger, "v1": V1,
              "random": RandomCand, "first": FirstCand, "infosum": InfoSum}


def make(name, guess_timeout=60.0):
    ag = STRATEGIES[name](ai_args())
    ag.guess_timeout = guess_timeout
    return ag


# ===========================================================================
# 模擬器
# ===========================================================================
def solve(name, secret, guess_timeout, seed):
    """單一對手：喊到 4A 為止。回傳 (次數, 最長思考秒數)。"""
    random.seed(f"search-{seed}")
    ag = make(name, guess_timeout)
    ag.me, ag.secret = "p0", "0123"
    ag.cands, ag.hist = {"p1": list(ALL)}, {"p1": []}
    longest = 0.0
    for n in range(1, 30):
        t0 = time.monotonic()
        g = ag.choose(["p0", "p1"])
        longest = max(longest, time.monotonic() - t0)
        a, b = bc.score(g, secret)
        ag.on_result({"guess": g, "results": [{"player": "p1", "a": a, "b": b}],
                      "eliminated": ["p1"] if a == 4 else []})
        if a == 4:
            return n, longest
    return 99, longest


def play_game(names, seed, guess_timeout=60.0, max_turns=120, shuffle=True):
    """依 BC/1.0 規則模擬一局。names[i] 是第 i 位玩家的策略。
    shuffle=False 時喊數順序即為 names 的順序（用來研究座位）。
    回傳每位玩家的 (策略, 座位, 名次, 狀態, 出局回合) 與總回合數、逾時次數。"""
    rng = random.Random(f"secrets-{seed}")      # 秘密與順序用獨立亂數源，與 AI 搜尋用的亂數分開，
    random.seed(f"search-{seed}")               # 否則對手的 random.choice 會「剛好」重現同一個秘密
    pids = [f"p{i + 1}" for i in range(len(names))]
    agents = {}
    for pid, nm in zip(pids, names):
        ag = make(nm, guess_timeout)
        ag.me, ag.secret = pid, rng.choice(ALL)
        agents[pid] = ag
    order = pids[:]
    if shuffle:
        rng.shuffle(order)
    for pid in order:
        ag = agents[pid]
        ag.cands = {p: list(ALL) for p in order if p != pid}
        ag.hist = {p: [] for p in order if p != pid}
    status = {p: "ALIVE" for p in order}
    out_turn = {p: None for p in order}
    skips = {p: 0 for p in order}
    timeouts, longest = 0, 0.0
    turn, last = 0, -1
    reason = "LAST_PLAYER"
    while True:
        alive = [p for p in order if status[p] == "ALIVE"]
        if len(alive) <= 1:
            break
        if turn >= max_turns:
            reason = "MAX_TURNS"
            break
        turn += 1
        for k in range(1, len(order) + 1):
            g_pid = order[(last + k) % len(order)]
            if status[g_pid] == "ALIVE":
                last = (last + k) % len(order)
                break
        t0 = time.monotonic()
        guess = agents[g_pid].choose(alive)
        dt = time.monotonic() - t0
        longest = max(longest, dt)
        if dt > guess_timeout:                     # 模擬伺服器的喊數逾時
            timeouts += 1
            skips[g_pid] += 1
            msg = {"guess": None, "results": [], "eliminated": [], "forfeited": []}
            if skips[g_pid] >= 3:
                status[g_pid], out_turn[g_pid] = "FORFEIT", turn
                msg["forfeited"] = [g_pid]
        else:
            skips[g_pid] = 0
            results, elim = [], []
            for p in alive:
                if p == g_pid:
                    continue
                a, b = bc.score(guess, agents[p].secret)
                results.append({"player": p, "a": a, "b": b})
                if a == 4:
                    status[p], out_turn[p] = "GUESSED", turn
                    elim.append(p)
            msg = {"guess": guess, "results": results, "eliminated": elim, "forfeited": []}
        for ag in agents.values():
            if msg["guess"] is not None:
                ag.on_result(msg)
            else:
                for p in msg["forfeited"]:
                    ag.cands.pop(p, None)
    entries = [(p, "SURVIVOR" if status[p] == "ALIVE" else status[p], out_turn[p]) for p in order]
    rank = {pid: rk for pid, st, ot, rk in bc.compute_ranking(entries)}
    players = [{"strategy": names[pids.index(p)], "seat": order.index(p) + 1, "rank": rank[p],
                "status": entries[i][1], "out_turn": out_turn[p]} for i, p in enumerate(order)]
    return {"players": players, "turns": turn, "reason": reason, "timeouts": timeouts, "longest": longest}


def _solo_task(t):
    return solve(*t)


def _game_task(t):
    return play_game(*t)


def pmap(fn, tasks, jobs):
    if jobs <= 1:
        return [fn(t) for t in tasks]
    with mp.Pool(jobs) as pool:
        return pool.map(fn, tasks, chunksize=max(1, len(tasks) // (jobs * 8)))


# ===========================================================================
# 統計小工具
# ===========================================================================
def wilson(k, n, z=1.96):
    """二項比例的 95% Wilson 信賴區間。"""
    if n == 0:
        return 0.0, 0.0
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return c - h, c + h


def binom_p(k, n):
    """雙尾二項檢定 p 值（H0：p = 0.5），用常態近似。"""
    if n == 0:
        return 1.0
    zv = abs(k - n / 2) / math.sqrt(n / 4)
    return math.erfc(zv / math.sqrt(2))


def pct(x):
    return f"{100 * x:.1f}%"


def md_table(header, rows):
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


# ===========================================================================
# 實驗
# ===========================================================================
def exp_solo(a):
    """E1 單一對手解題次數分布：每個策略面對同一組秘密。"""
    rng = random.Random(a.seed)
    secrets_ = ALL[:] if a.n >= len(ALL) else rng.sample(ALL, a.n)
    names = a.strategies or ["current", "nobook", "v1", "random", "first"]
    rows, data = [], {}
    for nm in names:
        t0 = time.time()
        res = pmap(_solo_task, [(nm, s, a.guess_timeout, a.seed * 100003 + i) for i, s in enumerate(secrets_)],
                   a.jobs)
        cnt = [r[0] for r in res]
        dist = {k: cnt.count(k) for k in sorted(set(cnt))}
        data[nm] = {"mean": statistics.mean(cnt), "stdev": statistics.pstdev(cnt), "max": max(cnt),
                    "dist": dist, "longest_think": max(r[1] for r in res), "seconds": time.time() - t0}
        d = data[nm]
        rows.append([STRATEGIES[nm].label, f"{d['mean']:.3f}", f"{d['stdev']:.2f}", d["max"],
                     " ".join(f"{k}:{v}" for k, v in dist.items()), f"{d['longest_think']:.2f}s"])
        print(f"  {STRATEGIES[nm].label}: 平均 {d['mean']:.3f}，最多 {d['max']}（{d['seconds']:.0f} 秒）", flush=True)
    md = (f"### E1 單一對手解題（{len(secrets_)} 個秘密，喊數時限 {a.guess_timeout:g} 秒）\n\n"
          + md_table(["策略", "平均次數", "標準差", "最多", "次數分布（次數:個數）", "最長單次思考"], rows))
    return {"n": len(secrets_), "guess_timeout": a.guess_timeout, "results": data}, md


def exp_timelimit(a):
    """E2 喊數時限 → AI 搜尋預算（時限×0.3，0.15–2 秒）→ 解題次數與最長思考時間。"""
    rng = random.Random(a.seed)
    secrets_ = rng.sample(ALL, min(a.n, len(ALL)))
    rows, data = [], {}
    for gt in a.limits:
        res = pmap(_solo_task, [("current", s, gt, a.seed * 7 + i) for i, s in enumerate(secrets_)], a.jobs)
        cnt = [r[0] for r in res]
        think = [r[1] for r in res]
        budget = max(0.15, min(2.0, gt * 0.3))
        data[str(gt)] = {"budget": budget, "mean": statistics.mean(cnt), "max": max(cnt),
                         "longest_think": max(think), "over_limit": sum(t > gt for t in think)}
        d = data[str(gt)]
        rows.append([f"{gt:g} 秒", f"{budget:.2f} 秒", f"{d['mean']:.3f}", d["max"], f"{d['longest_think']:.2f} 秒",
                     d["over_limit"]])
        print(f"  時限 {gt:g}s：平均 {d['mean']:.3f}，最長思考 {d['longest_think']:.2f}s", flush=True)
    md = (f"### E2 喊數時限的影響（目前版本，{len(secrets_)} 個秘密）\n\n"
          + md_table(["喊數時限", "搜尋預算", "平均次數", "最多", "最長單次思考", "超過時限次數"], rows))
    return {"n": len(secrets_), "results": data}, md


def exp_duel(a):
    """E3 2 人對戰：目前版本 vs 其他策略；一半局數目前版本先手、一半後手。"""
    names = a.strategies or ["v1", "nobook", "nodanger", "random", "first", "infosum", "current"]
    rows, data = [], {}
    for nm in names:
        tasks = []
        for i in range(a.games):
            pair = ["current", nm] if i % 2 == 0 else [nm, "current"]
            tasks.append((pair, a.seed * 1000003 + i, a.guess_timeout, 120, False))
        res = pmap(_game_task, tasks, a.jobs)
        win = first = 0
        turns = []
        for i, g in enumerate(res):
            winner = next(p for p in g["players"] if p["rank"] == 1)
            # 目前版本固定是 names 中的 p1（偶數局）或 p2（奇數局）
            cur_seat = 1 if i % 2 == 0 else 2
            win += winner["seat"] == cur_seat
            first += winner["seat"] == 1
            turns.append(g["turns"])
        lo, hi = wilson(win, a.games)
        data[nm] = {"games": a.games, "current_wins": win, "first_mover_wins": first,
                    "ci95": [lo, hi], "p_value": binom_p(win, a.games), "mean_turns": statistics.mean(turns)}
        rows.append([STRATEGIES[nm].label, a.games, f"{win}（{pct(win / a.games)}）", f"{pct(lo)}–{pct(hi)}",
                     f"{binom_p(win, a.games):.3g}", pct(first / a.games), f"{statistics.mean(turns):.2f}"])
        print(f"  目前版本 vs {STRATEGIES[nm].label}：{win}/{a.games} 勝，先手勝 {pct(first / a.games)}", flush=True)
    md = (f"### E3 2 人對戰：目前版本 vs 各策略（每組 {a.games} 局，先後手各半）\n\n"
          + md_table(["對手策略", "局數", "目前版本勝", "勝率 95% 信賴區間", "p 值（H0=50%）", "先手勝率",
                      "平均回合"], rows)
          + "\n\n「目前版本 vs 目前版本」那一列的勝率應接近 50%，可當作模擬器沒有偏差的對照。")
    return {"results": data}, md


def exp_seats(a):
    """E4 2–6 人純目前版本：每個喊數順位（座位）的勝率與平均名次。"""
    rows, data = [], {}
    for n in range(2, 7):
        tasks = [(["current"] * n, a.seed * 999983 + n * 100000 + i, a.guess_timeout, 120, False)
                 for i in range(a.games)]
        res = pmap(_game_task, tasks, a.jobs)
        wins = [0] * n
        ranks = [[] for _ in range(n)]
        turns = [g["turns"] for g in res]
        for g in res:
            for p in g["players"]:
                ranks[p["seat"] - 1].append(p["rank"])
                wins[p["seat"] - 1] += p["rank"] == 1
        data[n] = {"games": a.games, "win_by_seat": wins, "mean_rank_by_seat": [statistics.mean(r) for r in ranks],
                   "mean_turns": statistics.mean(turns), "max_turns": max(turns),
                   "reasons": {r: sum(g["reason"] == r for g in res) for r in ("LAST_PLAYER", "MAX_TURNS")}}
        rows.append([f"{n} 人", a.games, f"{statistics.mean(turns):.1f}（最多 {max(turns)}）",
                     " / ".join(pct(w / a.games) for w in wins),
                     " / ".join(f"{statistics.mean(r):.2f}" for r in ranks)])
        print(f"  {n} 人：勝率依座位 " + " ".join(pct(w / a.games) for w in wins), flush=True)
    md = (f"### E4 喊數順序的影響（全為目前版本，每種人數 {a.games} 局）\n\n"
          + md_table(["人數", "局數", "平均回合", "第 1 / 2 / … 位喊數者的第一名比例", "各座位平均名次"], rows)
          + f"\n\n若順序沒有影響，n 人局每個座位的第一名比例應約為 1/n。")
    return {"results": data}, md


def exp_mixed(a):
    """E5 4 人混合局：座位隨機，比較各策略的平均名次與第一名比例。"""
    lineups = [["current", "current", "v1", "v1"],
               ["current", "current", "infosum", "infosum"],
               ["current", "current", "random", "random"],
               ["current", "v1", "infosum", "random"]]
    rows, data = [], {}
    for li, lineup in enumerate(lineups):
        tasks = [(lineup, a.seed * 31337 + li * 100000 + i, a.guess_timeout, 120, True) for i in range(a.games)]
        res = pmap(_game_task, tasks, a.jobs)
        per = {}
        for g in res:
            for p in g["players"]:
                d = per.setdefault(p["strategy"], {"ranks": [], "wins": 0, "norm": []})
                d["ranks"].append(p["rank"])
                d["wins"] += p["rank"] == 1
                d["norm"].append((p["rank"] - 1) / 3)
        key = " + ".join(STRATEGIES[s].label for s in lineup)
        data[key] = {}
        for s, d in per.items():
            k = lineup.count(s)
            m = statistics.mean(d["norm"])
            se = statistics.pstdev(d["norm"]) / math.sqrt(len(d["norm"]))
            data[key][s] = {"mean_rank": statistics.mean(d["ranks"]), "norm_rank": m, "se": se,
                            "win_rate": d["wins"] / (a.games * k)}
            rows.append([key, STRATEGIES[s].label, f"{statistics.mean(d['ranks']):.2f}", f"{m:.3f} ± {1.96 * se:.3f}",
                         pct(d["wins"] / (a.games * k))])
        print(f"  {key}：" + "，".join(f"{STRATEGIES[s].label} {data[key][s]['norm_rank']:.3f}" for s in per),
              flush=True)
    md = (f"### E5 4 人混合策略局（每種組合 {a.games} 局，座位隨機）\n\n"
          + md_table(["組合", "策略", "平均名次", "正規化名次（0＝第一，1＝最後）±95%", "每人第一名比例"], rows)
          + "\n\n每人第一名比例的基準是 25%。")
    return {"results": data}, md


def exp_network(a):
    """E6 真正的網路對局：bc.py server --bots，統計結束原因、逾時、棄權、揭示驗證。"""
    port = a.port
    with tempfile.TemporaryDirectory() as logdir:
        cmd = [sys.executable, os.path.join(HERE, "bc.py"), "server", "--host", "127.0.0.1", "--port", str(port),
               "--players", str(a.players), "--bots", str(a.players), "--games", str(a.games),
               "--guess-timeout", str(a.guess_timeout), "--feedback-timeout", str(a.guess_timeout),
               "--commit-timeout", str(a.guess_timeout), "--reveal-timeout", str(a.guess_timeout),
               "--log-dir", logdir]
        print("  " + " ".join(cmd), flush=True)
        t0 = time.time()
        env = dict(os.environ, BC_LLM_PROVIDER="off")      # 伺服器啟動的 AI 一律只用演算法
        subprocess.run(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=a.games * 120, env=env)
        elapsed = time.time() - t0
        games = []
        for path in sorted(glob.glob(os.path.join(logdir, "*.jsonl"))):
            msgs = []
            with open(path, encoding="utf-8") as f:
                for ln in f:
                    try:
                        rec = json.loads(ln)
                    except ValueError:
                        continue
                    m = rec.get("msg")
                    if isinstance(m, dict):
                        msgs.append((rec.get("dir"), m))
            over = [m for _, m in msgs if m.get("type") == "GAME_OVER"]
            # 廣播訊息在日誌中對每條連線各記一次，依 turn_id／player 去重
            res = list({m.get("turn_id"): m for _, m in msgs if m.get("type") == "TURN_RESULT"}.values())
            rev = list({m.get("player"): m for _, m in msgs if m.get("type") == "REVEALED"}.values())
            errs = [m for d, m in msgs if m.get("type") == "ERROR" and d == "send"]
            if not over:
                continue
            games.append({"reason": over[-1].get("reason"), "turns": over[-1].get("turns"),
                          "skipped": sum(bool(m.get("skipped")) for m in res),
                          "forfeited": sum(len(m.get("forfeited", [])) for m in res),
                          "disqualified": sum(len(m.get("disqualified", [])) for m in res),
                          "reveals": len(rev), "reveal_ok": sum(m.get("verdict") == "OK" for m in rev),
                          "errors": len(errs)})
    n = len(games)
    summ = {"games_requested": a.games, "games_logged": n, "players": a.players, "timeout": a.guess_timeout,
            "elapsed_s": elapsed,
            "reasons": {r: sum(g["reason"] == r for g in games) for r in {g["reason"] for g in games}},
            "mean_turns": statistics.mean(g["turns"] for g in games) if games else None,
            "skipped": sum(g["skipped"] for g in games), "forfeited": sum(g["forfeited"] for g in games),
            "disqualified": sum(g["disqualified"] for g in games), "errors": sum(g["errors"] for g in games),
            "reveals": sum(g["reveals"] for g in games), "reveal_ok": sum(g["reveal_ok"] for g in games)}
    print(f"  {n} 局完成，{elapsed:.0f} 秒；{summ}", flush=True)
    md = (f"### E6 真正網路對局（`bc.py server --players {a.players} --bots {a.players}`，所有時限 {a.guess_timeout:g} 秒）\n\n"
          + md_table(["局數", "結束原因", "平均回合", "逾時跳過", "棄權", "DQ", "ERROR", "揭示 OK", "耗時"],
                     [[n, "、".join(f"{k} {v}" for k, v in summ["reasons"].items()),
                       f"{summ['mean_turns']:.1f}" if games else "-", summ["skipped"], summ["forfeited"],
                       summ["disqualified"], summ["errors"], f"{summ['reveal_ok']}/{summ['reveals']}",
                       f"{elapsed:.0f} 秒"]]))
    return summ, md


EXPERIMENTS = {"solo": exp_solo, "timelimit": exp_timelimit, "duel": exp_duel, "seats": exp_seats,
               "mixed": exp_mixed, "network": exp_network}


def main():
    ap = argparse.ArgumentParser(description="BC/1.0 AI 對戰實驗（純演算法，不用 LLM）")
    ap.add_argument("experiment", choices=list(EXPERIMENTS) + ["all"])
    ap.add_argument("--n", type=int, default=1000, help="solo／timelimit 的秘密個數（5040＝全部）")
    ap.add_argument("--games", type=int, default=None, help="每組對局數")
    ap.add_argument("--guess-timeout", type=float, default=None, help="喊數時限（模擬預設 60，network 預設 1.5）")
    ap.add_argument("--limits", type=float, nargs="+", default=[0.5, 1.0, 1.5, 3.0, 60.0],
                    help="timelimit 實驗要比較的喊數時限")
    ap.add_argument("--strategies", nargs="+", choices=list(STRATEGIES), default=None)
    ap.add_argument("--players", type=int, default=6, help="network 實驗每局人數")
    ap.add_argument("--port", type=int, default=5940, help="network 實驗用的埠號")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    ap.add_argument("--out", default=os.path.join(HERE, "experiments"))
    a = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    os.makedirs(a.out, exist_ok=True)
    names = ["solo", "timelimit", "duel", "seats", "mixed"] if a.experiment == "all" else [a.experiment]
    defaults = {"duel": 400, "seats": 300, "mixed": 300, "network": 100}
    sections = []
    for nm in names:
        ea = argparse.Namespace(**vars(a))
        if ea.games is None:
            ea.games = defaults.get(nm, 0)
        if ea.guess_timeout is None:
            ea.guess_timeout = 1.5 if nm == "network" else 60.0
        print(f"== {nm} ==", flush=True)
        t0 = time.time()
        data, md = EXPERIMENTS[nm](ea)
        data["_seconds"] = time.time() - t0
        data["_seed"] = a.seed
        with open(os.path.join(a.out, f"{nm}.json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        with open(os.path.join(a.out, f"{nm}.md"), "w", encoding="utf-8") as f:
            f.write(md + "\n")
        print(md + "\n", flush=True)
        sections.append(md)
    if a.experiment == "all":
        with open(os.path.join(a.out, "report.md"), "w", encoding="utf-8") as f:
            f.write("# BC/1.0 AI 對戰實驗結果（純演算法）\n\n" + "\n\n".join(sections) + "\n")


if __name__ == "__main__":
    main()
