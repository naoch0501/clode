"""marks.csv の各レースについて出馬表と結果を取り、馬ごとの特徴量の表 features.csv を作る。"""
import csv
import re
from collections import defaultdict

from rakuten import fetch, parse_card, parse_result

MARK_ORDER = {"◎": 1, "○": 2, "▲": 3, "△": 4}


def bucket_idx(dist, labels):
    for i, lab in enumerate(labels or []):
        nums = [int(x) for x in re.findall(r"\d+", lab)]
        if "以下" in lab and dist <= nums[0]:
            return i
        if "以上" in lab and dist >= nums[0]:
            return i
        if len(nums) == 2 and nums[0] <= dist <= nums[1]:
            return i
    return None


def rate(rec):
    if not rec:
        return None, 0
    n = sum(rec)
    return (sum(rec[:3]) / n if n else None), n


def load_marks(path="marks.csv"):
    races = {}
    for r in csv.DictReader(open(path, encoding="utf-8")):
        d = races.setdefault(r["race_id"], {"meta": r, "marks": {}})
        for n in r["horses"].split():
            d["marks"][int(n)] = r["mark"]
    return races


def features(race, h, result):
    f = {"num": h["num"], "name": h["name"], "odds": h["odds"], "pop": h["pop"],
         "sexage": h["sexage"], "kinryo": h["kinryo"], "jockey": h["jockey"],
         "jockey_top3": h["jockey_top3"], "bw_diff": h["bw_diff"], "sire": h["sire"]}
    past = h["past"]
    f["age"] = int(re.sub(r"\D", "", h["sexage"] or "0") or 0)
    f["n_past"] = len(past)
    f["jra_in5"] = int(any(p.get("jra") for p in past))
    last = past[0] if past else {}
    f["last_place"] = last.get("place")
    f["last_margin"] = last.get("margin")
    f["last_pop"] = last.get("pop")
    f["last_dist"] = last.get("dist")
    f["dist_change"] = (race["dist"] - last["dist"]) if last.get("dist") else None
    f["jockey_change"] = int(bool(last.get("raw")) and h["jockey"] not in last.get("raw", ""))
    places = [p["place"] for p in past[:3] if p.get("place")]
    f["avg_place3"] = sum(places) / len(places) if places else None
    margins = [p["margin"] for p in past if p.get("margin") is not None]
    f["best_margin5"] = min(margins) if margins else None
    f["top3_in5"] = sum(1 for p in past if p.get("place") and p["place"] <= 3)
    bi = bucket_idx(race["dist"], race.get("dist_buckets"))
    rec = h.get(f"rec_d{bi + 1}") if bi is not None else None
    f["distb_top3rate"], f["distb_starts"] = rate(rec)
    f["dist_top3rate"], f["dist_starts"] = rate(h.get("rec_dist"))
    f["venue_top3rate"], f["venue_starts"] = rate(h.get("rec_venue"))
    f["all_top3rate"], f["all_starts"] = rate(h.get("rec_all"))
    # 同距離帯で一番走っている距離区分か（得意距離）
    recs = [h.get(f"rec_d{i}") or [0, 0, 0, 0] for i in range(1, 5)]
    starts = [sum(r) for r in recs]
    f["main_bucket"] = int(bi is not None and starts[bi] == max(starts) and max(starts) > 0)
    order = {num: pos for pos, num in result.get("order", [])}
    f["finish"] = order.get(h["num"])
    return f


def main():
    races = load_marks()
    rows = []
    for rid, d in races.items():
        race = parse_card(fetch("race_card", rid))
        try:
            result = parse_result(fetch("race_performance", rid))
        except Exception:
            result = {}
        for h in race["horses"]:
            if h["scratched"]:
                continue
            f = features(race, h, result)
            m = d["marks"].get(h["num"], "")
            f.update({"race_id": rid, "date": d["meta"]["date"], "venue": d["meta"]["venue"],
                      "race_no": d["meta"]["race_no"], "free": d["meta"]["free"],
                      "dist": race["dist"], "field": race["field"], "mark": m,
                      "mark_rank": MARK_ORDER.get(m, 9)})
            rows.append(f)
    keys = list(rows[0].keys())
    with open("features.csv", "w", encoding="utf-8", newline="") as fp:
        w = csv.DictWriter(fp, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    print(len(rows), "horses from", len(races), "races")


if __name__ == "__main__":
    main()
