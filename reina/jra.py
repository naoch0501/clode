"""JRA公式サイト（www.jra.go.jp）から当日の単勝・複勝オッズを取る。

使い方:
  python jra.py 20261212 中京 6
  → 馬番、馬名、単勝、複勝、人気 を表示
"""
import re
import sys
import urllib.parse
import urllib.request

from bs4 import BeautifulSoup

URL = "https://www.jra.go.jp/JRADB/accessO.html"
VENUES = {"札幌": "01", "函館": "02", "福島": "03", "新潟": "04", "東京": "05",
          "中山": "06", "中京": "07", "京都": "08", "阪神": "09", "小倉": "10"}


def post(cname):
    data = urllib.parse.urlencode({"cname": cname}).encode()
    req = urllib.request.Request(URL, data=data, headers={"User-Agent": "Mozilla/5.0"})
    return urllib.request.urlopen(req, timeout=30).read().decode("shift_jis", "ignore")


def race_cname(date, venue, race_no):
    top = post("pw15oli00/6D")
    code = VENUES[venue]
    m = re.search(rf"pw15orl00{code}\d{{8}}{date}/[0-9A-F]{{2}}", top)
    if not m:
        raise SystemExit(f"{date} {venue} のオッズが見つかりません（発売前か、開催がない）")
    lst = post(m.group())
    m = re.search(rf"pw151ou\w{{2}}{code}\d{{8}}{race_no:02d}{date}Z/[0-9A-F]{{2}}", lst)
    if not m:
        raise SystemExit(f"{venue}{race_no}R の単勝オッズが見つかりません")
    return m.group()


def win_odds(date, venue, race_no):
    soup = BeautifulSoup(post(race_cname(date, venue, race_no)), "html.parser")
    rows = []
    for tr in soup.select("table tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        # 枠番の列が空か省略されているので、「馬番・馬名・単勝・複勝」の並びを探す
        for i in range(len(cells) - 3):
            if re.fullmatch(r"\d{1,2}", cells[i]) and re.fullmatch(r"[\d.]+|取消|除外", cells[i + 2]) \
                    and re.search(r"\d+\.\d\s*-\s*\d+\.\d|取消|除外", cells[i + 3]):
                num, name, win, place = cells[i:i + 4]
                rows.append({"num": int(num), "name": name,
                             "win": float(win) if re.fullmatch(r"[\d.]+", win) else None,
                             "place": place})
                break
    valid = sorted([r for r in rows if r["win"]], key=lambda r: r["win"])
    for k, r in enumerate(valid, 1):
        r["pop"] = k
    return rows


if __name__ == "__main__":
    date, venue, rno = sys.argv[1], sys.argv[2], int(sys.argv[3])
    for r in sorted(win_odds(date, venue, rno), key=lambda r: r.get("pop", 99)):
        print(f'{r.get("pop", "-"):>2}人気  {r["num"]:>2}番 {r["name"]:<14} 単勝{r["win"]}  複勝{r["place"]}')
