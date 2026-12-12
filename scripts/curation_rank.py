"""Pure deterministic curation ranking and selection; no I/O."""
from dataclasses import asdict
from datetime import timedelta
import math
import re

from curation_core import need, positive, utc


def focus_rank(policy, eligible, events, as_of):
    f = policy["focus"]
    start = as_of - timedelta(days=f["lookback_days"])
    catalogue = {row["id"]: row for row in policy["projects"] if row["focus"]}
    need(eligible <= {identity for identity, row in catalogue.items()
                      if row["role"] == "product"}, "invalid eligible family")
    grouped = {identity: [] for identity in eligible}
    seen = {}
    for event in events:
        row = catalogue.get(event.repo)
        need(row and row["family"] == event.family and event.kind in f["weights"] and
             event.source == ("release" if event.kind == "release" else "pr") and
             positive(event.number), "invalid activity evidence")
        key = event.repo, event.source, event.number
        need(key not in seen or seen[key] == event, "conflicting activity identity")
        if key in seen:
            continue
        seen[key] = event
        if event.family in eligible and start <= utc(event.at) <= as_of:
            grouped[event.family].append(event)
    result = []
    for identity, group in grouped.items():
        completed = [event for event in group if event.kind != "open"]
        if len(completed) < f["minimum_completed"] or (
                as_of - max(utc(event.at) for event in completed)
                > timedelta(days=f["recent_days"])):
            continue
        opens = sorted((event for event in group if event.kind == "open"),
                       key=lambda e: (utc(e.at), e.repo, e.number), reverse=True)
        accepted = completed + opens[:f["open_limit"]]
        daily = {}
        for event in accepted:
            day = utc(event.at).date()
            daily[day] = daily.get(day, 0) + f["weights"][event.kind]
        completed_days = {utc(event.at).date() for event in completed}
        decay = lambda day: 2 ** (-(as_of.date() - day).days / f["half_life_days"])
        score = sum(math.log1p(min(f["daily_cap"], points)) * decay(day)
                    for day, points in sorted(daily.items()))
        score += f["active_day_weight"] * sum(decay(day) for day in sorted(completed_days))
        evidence = sorted(accepted, key=lambda e: (utc(e.at), e.repo, e.source, e.number),
                          reverse=True)
        result.append({"family": identity, "score": score, "completed": len(completed),
                       "active_days": len(completed_days), "evidence": [asdict(e) for e in evidence]})
    return sorted(result, key=lambda row: (-row["score"], row["family"]))


def focus_select(policy, ranked, as_of, previous=None):
    f = policy["focus"]
    need(previous is None or isinstance(previous, dict), "invalid previous state")
    scores = {row["family"]: row["score"] for row in ranked}
    order = list(scores)
    today = as_of.date().isoformat()
    old = previous or {"selected": [], "challenge": None, "date": None}
    need(isinstance(old.get("selected"), list) and
         all(positive(x) for x in old["selected"]) and
         len(set(old["selected"])) == len(old["selected"]) <= f["slots"],
         "invalid previous selection")
    old_date = old.get("date")
    need(old_date is None or (isinstance(old_date, str) and
         utc(old_date + "T00:00:00Z").date().isoformat() == old_date <= today),
         "invalid previous observation date")
    prior = old.get("challenge")
    if prior is not None:
        need(isinstance(prior, dict) and set(prior) == {"challenger", "incumbent", "count"} and
             len(old["selected"]) == f["slots"] and positive(prior["challenger"]) and
             prior["challenger"] not in old["selected"] and positive(prior["incumbent"]) and
             prior["incumbent"] in old["selected"] and positive(prior["count"]) and
             prior["count"] < f["confirm_days"] and old_date is not None,
             "invalid challenge state")
    chosen = [identity for identity in old["selected"] if identity in scores]
    for identity in order:
        if len(chosen) < f["slots"] and identity not in chosen:
            chosen.append(identity)
    challenger = next((identity for identity in order if identity not in chosen), None)
    challenge = None
    if chosen and challenger is not None and len(chosen) == f["slots"]:
        weak = min(chosen, key=lambda identity: (scores[identity], -identity))
        if scores[challenger] > scores[weak] * (1 + f["switch_margin"]):
            count = 1
            if (prior is not None and set(chosen) == set(old["selected"]) and
                    prior["challenger"] == challenger and prior["incumbent"] == weak):
                count = prior["count"] + int(old_date != today)
            if count >= f["confirm_days"]:
                chosen.remove(weak)
                chosen.append(challenger)
            else:
                challenge = {"challenger": challenger, "incumbent": weak, "count": count}
    chosen.sort(key=lambda identity: (-scores[identity], identity))
    return {"selected": chosen, "challenge": challenge, "date": today}


def featured_rank(p, candidates, focus=()):
    """Rank documented products with verified stable distribution; adoption is optional."""
    cfg = p["advanced"]["portfolio"]
    w = cfg["weights"]
    ranked = []
    for row in candidates:
        # A README or popularity alone cannot establish portfolio maturity.
        if not row["documented"] or not (row["stable_release"] or row.get("marketplace")):
            continue
        reasons = ["reviewable documentation", "stable distribution"]
        score = w["documented"] + w["stable_release"]
        stars = row.get("stars")
        downloads = (row.get("marketplace") or {}).get("downloads")
        bands = []
        if type(stars) is int and stars >= 0:
            bands.append(sum(stars >= t for t in cfg["star_thresholds"]))
        if type(downloads) is int and downloads >= 0:
            bands.append(sum(downloads >= t for t in cfg["marketplace"]["download_thresholds"]))
        if bands:
            band = min(cfg["max_adoption_band"], max(bands))
            score += band * w["adoption"]
            if band:
                reasons.append("public adoption signal")
        else:
            reasons.append("adoption unverified")
        if score >= cfg["min_score"]:
            ranked.append({**row, "score": score, "reasons": reasons})
    # Focus overlap is a tie-breaker, not a reason to select weak candidates.
    return sorted(ranked, key=lambda row: (-row["score"], row["id"] in focus,
                                           row["id"]))[:cfg["slots"]]


def latest_rank(rows, limit):
    selected, sources, urls = [], set(), set()
    for row in sorted(rows, key=lambda x: (-utc(x.get("sort_at") or x["published"]).timestamp(),
                                          x["source"], x["url"])):
        if row["source"] in sources or row["url"] in urls:
            continue
        selected.append(row)
        sources.add(row["source"])
        urls.add(row["url"])
        if len(selected) == limit:
            break
    return selected


def evidence_score(body, cfg):
    if not isinstance(body, str) or len(body) < cfg["min_body_chars"]:
        return 0, []
    reasons = sorted(name for name, rule in cfg["signals"].items()
                     if re.search(rule["pattern"], body, re.I))
    return sum(cfg["signals"][name]["points"] for name in reasons), reasons


def recent_outcome(at, now, cfg):
    return now - timedelta(days=cfg["recent_fix_days"]) <= at <= now


def impact_rank(rows, cfg):
    outcomes = sorted((row for row in rows if row.get("fix") or row["kind"] == "merged_pr"),
                      key=lambda x: (-utc(x["outcome_at"]).timestamp(), -x["score"], x["url"]))
    selected, repos, urls = [], set(), set()
    for row in outcomes:
        if row["repo"].casefold() in repos:
            continue
        selected.append(row)
        repos.add(row["repo"].casefold())
        urls.add(row["url"])
        if len(selected) == cfg["outcome_slots"]:
            break
    reports = sorted((row for row in rows if row["score"] >= cfg["min_score"] and
                      row["kind"] == "report" and not row.get("fix")),
                     key=lambda x: (-x["score"], -utc(x["created"]).timestamp(), x["url"]))
    count = 0
    for row in reports:
        if row["url"] in urls or row["repo"].casefold() in repos:
            continue
        selected.append(row)
        repos.add(row["repo"].casefold())
        urls.add(row["url"])
        count += 1
        if count == cfg["report_slots"]:
            break
    return selected
