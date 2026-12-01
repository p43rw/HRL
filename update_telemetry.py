#!/usr/bin/env python3
import os
import json
import subprocess
import urllib.request
from html.parser import HTMLParser
from datetime import datetime, timezone

# Ensure working directory is the repository root
os.chdir('/etc/HRL')

print(f"[{datetime.now(timezone.utc)}] Starting telemetry, contest, and DXpedition poll...")

# 1. Fetch HamQsl XML & NOAA Boulder JSON
try:
    req = urllib.request.urlopen('https://www.hamqsl.com/solarxml.php', timeout=15)
    with open('solar-cache.xml', 'w') as f:
        f.write(req.read().decode('utf-8'))
    print('Successfully fetched HamQsl XML')
except Exception as e:
    print(f'Error fetching HamQsl: {e}')

try:
    req = urllib.request.urlopen('https://services.swpc.noaa.gov/json/boulder_k_index_1m.json', timeout=15)
    with open('boulder-cache.json', 'w') as f:
        f.write(req.read().decode('utf-8'))
    print('Successfully fetched NOAA Boulder JSON')
except Exception as e:
    print(f'Error fetching Boulder K-index: {e}')

# 2. Fetch and Parse WA7BNM Contest Calendar (contestcal.php)
try:
    req = urllib.request.Request('https://www.contestcalendar.com/contestcal.php', headers={'User-Agent': 'HamRadioLive-Bot/1.0'})
    with urllib.request.urlopen(req, timeout=15) as response:
        html_data = response.read().decode('utf-8', errors='ignore')

    contests = []
    current_month = "Upcoming"
    rows = html_data.split('<tr>')

    for row in rows:
        import re
        month_match = re.search(r'<strong>\s*([A-Za-z]+\s+\d{4})\s*</strong>', row)
        if month_match:
            current_month = month_match.group(1).strip()
            continue

        if 'contestdetails.php?ref=' in row:
            link_match = re.search(r'href="(contestdetails\.php\?ref=\d+)"', row)
            link = "https://www.contestcalendar.com/" + link_match.group(1) if link_match else ""

            tds = row.split('</td>')
            if len(tds) >= 2:
                title = re.sub(r'<[^>]+>', '', tds[0]).replace('+', '').strip()
                time_str = re.sub(r'<[^>]+>', ' ', tds[1])
                time_str = re.sub(r'&nbsp;', ' ', time_str)
                time_str = ' '.join(time_str.split()).strip()

                if title:
                    contests.append({
                        "month": current_month,
                        "title": title,
                        "time": time_str,
                        "link": link,
                        "description": f"{time_str} — {current_month}"
                    })

    contest_output = {
        "updated": datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC'),
        "count": len(contests),
        "contests": contests
    }
    with open('contest-cache.json', 'w', encoding='utf-8') as f:
        json.dump(contest_output, f, indent=2, ensure_ascii=False)
    print(f'Successfully generated contest-cache.json with {len(contests)} contests from contestcal.php')
except Exception as e:
    print(f'Error fetching/parsing contestcal.php: {e}')

# 3. Fetch and Parse NG3K DXpedition Schedule using HTMLParser
class ADXOParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_item = False
        self.in_cell = False
        self.current_row = []
        self.current_cell = ""
        self.call_link = ""
        self.dxpeditions = []
        self.current_month = "Upcoming"
        self.cell_index = 0

    def handle_starttag(self, tag, attrs):
        attr_dict = dict(attrs)
        if tag == "tr" and "adxoitem" in attr_dict.get("class", ""):
            self.in_item = True
            self.current_row = []
            self.cell_index = 0
            self.call_link = ""
        elif self.in_item and tag in ["td", "th"]:
            self.in_cell = True
            self.current_cell = ""
        elif self.in_item and self.in_cell and tag == "a":
            if self.cell_index == 3 and not self.call_link:
                self.call_link = attr_dict.get("href", "")

    def handle_endtag(self, tag):
        if self.in_item and tag in ["td", "th"]:
            self.in_cell = False
            self.current_row.append(self.current_cell.strip())
            self.cell_index += 1
        elif tag == "tr" and self.in_item:
            self.in_item = False
            if len(self.current_row) >= 6:
                start_date = self.current_row[0]
                end_date = self.current_row[1]
                entity = self.current_row[2]
                callsign = self.current_row[3].split()[0] if self.current_row[3] else ""
                qsl = self.current_row[4]
                # Grab the last element as info notes safely
                info = self.current_row[-1] if len(self.current_row) > 5 else ""
                
                if callsign and entity:
                    self.dxpeditions.append({
                        "month": self.current_month,
                        "startDate": start_date,
                        "endDate": end_date,
                        "entity": entity,
                        "callsign": callsign,
                        "callLink": self.call_link,
                        "qsl": qsl,
                        "info": info
                    })

    def handle_data(self, data):
        if self.in_cell:
            self.current_cell += " " + data

try:
    req = urllib.request.Request('https://www.ng3k.com/Misc/adxo.html', headers={'User-Agent': 'HamRadioLive-Bot/1.0'})
    with urllib.request.urlopen(req, timeout=15) as response:
        html_content = response.read().decode('latin-1', errors='ignore')

    parser = ADXOParser()
    parser.feed(html_content)

    dx_output = {
        "updated": datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC'),
        "count": len(parser.dxpeditions),
        "dxpeditions": parser.dxpeditions
    }
    with open('dxpeditions-cache.json', 'w', encoding='utf-8') as f:
        json.dump(dx_output, f, indent=2, ensure_ascii=False)
    print(f'Successfully generated dxpeditions-cache.json with {len(parser.dxpeditions)} records using HTMLParser')
except Exception as e:
    print(f'Error fetching/parsing NG3K adxo.html: {e}')

# 4. Fetch Tropospheric Ducting Forecast
locations = {
    'EU-W': {'lat': 52.1, 'lon': 5.1, 'name': 'Western Europe (North Sea / UK)'},
    'US-E': {'lat': 40.7, 'lon': -74.0, 'name': 'US Northeast & Mid-Atlantic'},
    'US-W': {'lat': 37.7, 'lon': -122.4, 'name': 'US West Coast / Pacific'}
}

tropo_results = []
for code, loc in locations.items():
    url = f'https://api.open-meteo.com/v1/forecast?latitude={loc["lat"]}&longitude={loc["lon"]}&hourly=pressure_msl,relative_humidity_2m&forecast_days=1'
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'HamRadioLive-Bot/1.0'})
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.loads(response.read().decode())
            hourly = data.get('hourly', {})
            pressures = hourly.get('pressure_msl', [1013])
            humidities = hourly.get('relative_humidity_2m', [50])

            cur_p = pressures[0] if pressures else 1013
            cur_h = humidities[0] if humidities else 50

            p_score = max(0, min(50, (cur_p - 1013) * 4))
            h_score = max(0, (100 - cur_h) * 0.3)
            total_score = int(min(100, max(10, p_score + h_score + 15)))

            status = 'Verified Active Opening (Level 3)' if total_score >= 70 else ('Moderate Ducting (Level 2)' if total_score >= 40 else 'Normal / Weak (Level 1)')

            tropo_results.append({
                'region_code': code,
                'name': loc['name'],
                'pressure': cur_p,
                'score': total_score,
                'status': status,
                'live_verified': True
            })
    except Exception as e:
        print(f'Error fetching tropo for {code}: {e}')
        tropo_results.append({
            'region_code': code,
            'name': loc['name'],
            'pressure': 1013,
            'score': 15,
            'status': 'Normal / Weak (Level 1)',
            'live_verified': False
        })

output = {
    'updated': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC'),
    'regions': tropo_results
}

with open('tropo-cache.json', 'w') as f:
    json.dump(output, f, indent=2)
print('Successfully generated tropo-cache.json')

# 5. Git Commit and Push
subprocess.run(['git', 'add', 'solar-cache.xml', 'boulder-cache.json', 'tropo-cache.json', 'contest-cache.json', 'dxpeditions-cache.json'], check=False)

status_res = subprocess.run(['git', 'diff', '--quiet', '--staged'], capture_output=True)
if status_res.returncode != 0:
    subprocess.run(['git', 'commit', '-m', 'Auto-update telemetry, contest-cache, and dxpeditions-cache [skip ci]'], check=True)
    subprocess.run(['git', 'push', 'origin', 'main'], check=True)
    print('Successfully committed and pushed telemetry, contest, and DXpedition updates.')
else:
    print('No changes detected in cache files. Skipping push.')
