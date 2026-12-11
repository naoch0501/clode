"""楽天競馬の出馬表・払戻ページを読み取る。

使い方:
  python rakuten.py card 202612112726200311   # 出馬表を JSON で表示
"""
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

from bs4 import BeautifulSoup

BASE = "https://keiba.rakuten.co.jp"
CACHE = Path(__file__).with_name("cache")
UA = {"User-Agent": "Mozilla/5.0"}


def fetch(kind, race_id, refresh=False):
    """kind: race_card | race_performance | odds_tanfuku"""
    CACHE.mkdir(exist_ok=True)
    path = CACHE / f"{kind}_{race_id}.html"
    if path.exists() and not refresh:
        return path.read_text(encoding="utf-8")
    url = {
        "race_card": f"{BASE}/race_card/list/RACEID/{race_id}",
        "race_performance": f"{BASE}/race_performance/list/RACEID/{race_id}",
        "odds_tanfuku": f"{BASE}/odds/tanfuku/RACEID/{race_id}",
    }[kind]
    req = urllib.request.Request(url, headers=UA)
    html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
    path.write_text(html, encoding="utf-8")
    time.sleep(1)
    return html


def _txt(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def _num(s, cast=float):
    m = re.search(r"-?\d+(?:\.\d+)?", s or "")
    return cast(m.group()) if m else None


def _records(td):
    """成績欄（textSet の 1着-2着-3着-着外）を [[a,b,c,d], ...] で返す"""
    out = []
    for ts in td.select("div.textSet") if td else []:
        nums = [int(x) for x in re.findall(r"\d+", ts.get_text(" "))]
        if len(nums) == 4:
            out.append(nums)
    return out


def _past(td):
    t = td.get_text("\n", strip=True)
    lines = [l.strip() for l in t.split("\n") if l.strip()]
    run = {"raw": " / ".join(lines)}
    place = td.select_one("span.place")
    run["place"] = _num(_txt(place), int) if place else None
    run["cond"] = _txt(td.select_one("span.stateInfo"))
    run["field"] = _num(_txt(td.select_one("span.numberInfo")), int)
    m = re.search(r"(\S+)\s+(\d\d)\.(\d\d)\.(\d\d)", t)
    if m:
        run["venue"] = m.group(1)
        run["date"] = f"20{m.group(2)}-{m.group(3)}-{m.group(4)}"
    run["race_name"] = _txt(td.select_one("span.raceName"))
    m = re.search(r"(外|内)?(\d{3,4})(右|左|直)?(ダ|芝|障)", t)
    if m:
        run["dist"] = int(m.group(2))
        run["surface"] = m.group(4)
    m = re.search(r"(\d+)人", t)
    run["pop"] = int(m.group(1)) if m else None
    m = re.search(r"\d:\d\d\.\d\s*\((-?\d+\.\d)\)", t)
    run["margin"] = float(m.group(1)) if m else None
    m = re.search(r"(\d\d\.\d)\s+(\d{3})k", t)
    run["last3f"] = float(m.group(1)) if m else None
    m = re.search(r"\n([\d\-]+(?:-\d+)+)\n", "\n" + t + "\n")
    run["corners"] = m.group(1) if m else None
    # クラス行（Ａ１Ａ２ / Ｃ３一 / 重賞１ など）: 日付・レース名の次の行
    cls = None
    rn = run["race_name"]
    for k, l in enumerate(lines):
        if rn and l.replace(" ", "") == rn.replace(" ", "") and k + 1 < len(lines):
            nxt = lines[k + 1]
            if not re.search(r"\d{3,4}(右|左|直)?(ダ|芝|障)", nxt):
                cls = nxt
            break
    run["class"] = cls
    run["jra"] = bool(run.get("venue", "").startswith("Ｊ"))
    return run


def parse_card(html):
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)
    race = {}
    m = re.search(r"(ダ|芝)\s*([\d,]+)m", text)
    if m:
        race["surface"] = m.group(1)
        race["dist"] = int(m.group(2).replace(",", ""))
    m = re.search(r"ダ：\s*(\S)", text)
    race["cond"] = m.group(1) if m else None
    m = re.search(r"発走時刻\s*(\d+:\d+)", text)
    race["post_time"] = m.group(1) if m else None
    horses = []
    for tr in soup.select("tr[data-grouping]"):
        num_td = tr.select_one("td.number")
        name_td = tr.select_one("td.name")
        if not (num_td and name_td):
            continue
        h = {"num": _num(_txt(num_td), int)}
        h["scratched"] = bool(re.search(r"除外|取消", _txt(tr.select_one("td.myForecast")) + _txt(num_td)))
        name_lines = [l.strip() for l in name_td.get_text("\n", strip=True).split("\n") if l.strip()]
        h["sire"] = name_lines[0] if name_lines else None
        h["name"] = _txt(name_td.select_one("span.mainHorse"))
        rate = _txt(name_td.select_one("span.rate"))
        h["odds"] = _num(rate.split("（")[0]) if rate and not rate.startswith("-") else None
        m = re.search(r"（(\d+)人気）", rate)
        h["pop"] = int(m.group(1)) if m else None
        m = re.search(r"\((.+?)\)", _txt(name_td.select_one("div.append")))
        h["damsire"] = m.group(1) if m else None
        prof = [l.strip() for l in tr.select_one("td.profile").get_text("\n", strip=True).split("\n") if l.strip()]
        h["sexage"] = prof[0] if prof else None
        h["kinryo"] = _num(prof[2]) if len(prof) > 2 else None
        h["jockey"] = _txt(tr.select_one("td.profile a"))
        h["jockey_win"] = _num(_txt(tr.select_one("td.profile span.hot")))
        h["jockey_top3"] = _num(_txt(tr.select_one("td.profile span.dark")))
        prof_txt = " ".join(prof)
        m = re.search(r"】\s*【[^】]*】\s*(\S+)$", prof_txt)
        h["trainer"] = m.group(1) if m else None
        wd = _txt(tr.select_one("td.weightDistance"))
        h["bw"] = _num(wd.split(" ")[0], int) if wd and wd[0].isdigit() else None
        m = re.search(r"([+\-±]\d+)", wd)
        h["bw_diff"] = None if not m else (0 if m.group(1).startswith("±") else int(m.group(1)))
        h["past"] = [_past(td) for td in tr.select("td.race")]
        recs = _records(tr.select_one("td.orderCourse"))
        keys = ["rec_all", "rec_venue", "rec_dist", "rec_course"]
        for k, v in zip(keys, recs):
            h[k] = v
        drecs = _records(tr.select_one("td.orderDistance"))
        for k, v in zip(["rec_d1", "rec_d2", "rec_d3", "rec_d4"], drecs):
            h[k] = v
        horses.append(h)
    # 持ち時計など rowspan 外の行は使わない
    for k, h in enumerate(horses):
        if h["num"] is None:
            h["num"] = (horses[k - 1]["num"] or 0) + 1 if k else 1
            h["scratched"] = True
    race["horses"] = horses
    race["field"] = sum(1 for h in horses if not h["scratched"])
    # 距離区分の見出し（例: 1400m以下 1401～1600 ...）
    m = re.search(r"当該コース\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)", text)
    race["dist_buckets"] = list(m.groups()) if m else None
    return race


def parse_result(html):
    soup = BeautifulSoup(html, "html.parser")
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    out = {"order": [], "pay": {}}
    i = text.find("■ 払戻金")
    if i >= 0:
        pay = text[i:i + 600]
        for kind in ["単勝", "複勝", "馬複", "馬単", "ワイド", "三連複", "三連単"]:
            m = re.search(kind + r" ([\d\- ]+?) ((?:[\d,]+ 円 ?)+)", pay)
            if m:
                combos = m.group(1).split()
                yens = [int(x.replace(",", "")) for x in re.findall(r"([\d,]+) 円", m.group(2))]
                out["pay"][kind] = list(zip(combos, yens))
    # 着順表
    for tr in soup.select("table tr"):
        tds = [_txt(td) for td in tr.find_all(["td", "th"])]
        if len(tds) >= 3 and re.fullmatch(r"\d+", tds[0] or "") and re.fullmatch(r"\d+", tds[2] or ""):
            out["order"].append((int(tds[0]), int(tds[2])))
    return out


if __name__ == "__main__":
    kind, rid = sys.argv[1], sys.argv[2]
    if kind == "card":
        print(json.dumps(parse_card(fetch("race_card", rid)), ensure_ascii=False, indent=1))
    else:
        print(json.dumps(parse_result(fetch("race_performance", rid)), ensure_ascii=False, indent=1))
