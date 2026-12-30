#!/usr/bin/env python3
"""TSE Prime stock scoring report.

Universe: TSE Prime domestic stocks, price 1,000-4,500 JPY,
market cap >= 100B JPY, 20-day avg turnover >= 100M JPY.
Final score is in [-1, +1] (sector-neutralized weighted average).
Outputs: data/scores_latest.csv, data/snapshots/YYYY-MM-DD.csv, docs/index.html
"""
import argparse
import html
import io
import json
import os
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[1]
JST = timezone(timedelta(hours=9))
PERIOD1 = 1735689600  # 2025-01-01 UTC
PERIOD2 = 1798761600  # 2027-01-01 UTC
UA = {'User-Agent': 'Mozilla/5.0'}

JPX_LIST_PAGE = os.environ.get(
    'JPX_LIST_PAGE',
    'https://www.jpx.co.jp/markets/statistics-equities/misc/01.html')
FUND_URL = os.environ.get(
    'FUNDAMENTALS_URL',
    'https://ichikon77.github.io/minervini/margin_fundamentals.json?v=2026-12-28')
MARGIN_URL = os.environ.get(
    'MARGIN_URL',
    'https://ichikon77.github.io/minervini/margin_all_history.json?v=2026-12-25')
MCAP_MIN_OKU = float(os.environ.get('MCAP_MIN_OKU', '1000'))
PRICE_MIN = float(os.environ.get('PRICE_MIN', '1000'))
PRICE_MAX = float(os.environ.get('PRICE_MAX', '4500'))
TURNOVER_MIN = float(os.environ.get('TURNOVER_MIN_YEN', '100000000'))


def fetch_listed_issues():
    resp = requests.get(JPX_LIST_PAGE, timeout=60, headers=UA)
    resp.raise_for_status()
    m = re.search(r'href="([^"]*data_j\.xlsx)"', resp.text)
    if not m:
        raise RuntimeError('data_j.xlsx link not found on JPX page')
    url = m.group(1)
    if url.startswith('/'):
        url = 'https://www.jpx.co.jp' + url
    data = requests.get(url, timeout=60, headers=UA)
    data.raise_for_status()
    df = pd.read_excel(io.BytesIO(data.content), dtype=str, engine='openpyxl')
    prime = df[df['市場・商品区分'] == 'プライム（内国株式）'].copy()
    out = pd.DataFrame({
        'code': prime['コード'].astype(str),
        'name': prime['銘柄名'],
        'sector33': prime['33業種区分'],
        'size': prime['規模区分'],
    })
    return out


def fetch_fundamentals():
    with urllib.request.urlopen(urllib.request.Request(FUND_URL, headers=UA), timeout=60) as r:
        j = json.load(r)
    stocks = j['stocks']
    return {code: float(v['mcap_oku']) for code, v in stocks.items()
            if isinstance(v, dict) and v.get('mcap_oku') is not None}


def fetch_margin_weeks():
    with urllib.request.urlopen(urllib.request.Request(MARGIN_URL, headers=UA), timeout=60) as r:
        return json.load(r)['weeks']


def download_recent(symbol):
    u = (f'https://query1.finance.yahoo.com/v8/finance/chart/{symbol}'
         f'?period1={PERIOD1}&period2={PERIOD2}&interval=1d'
         '&events=div%2Csplits&includeAdjustedClose=true')
    for attempt in range(3):
        try:
            resp = requests.get(u, timeout=30, headers=UA)
            if resp.status_code == 429:
                time.sleep(2 * (attempt + 1)); continue
            resp.raise_for_status()
            res = resp.json()['chart']['result'][0]
            ts = res['timestamp']; q = res['indicators']['quote'][0]
            adj = res['indicators']['adjclose'][0]['adjclose']
            df = pd.DataFrame({
                'date': [datetime.fromtimestamp(t, JST).date() for t in ts],
                'open_raw': q['open'], 'high_raw': q['high'], 'low_raw': q['low'],
                'close_raw': q['close'], 'adj_close': adj, 'volume': q['volume'],
            }).dropna(subset=['open_raw', 'close_raw', 'adj_close'])
            df['date'] = pd.to_datetime(df['date']); df = df.set_index('date')
            f = df['adj_close'] / df['close_raw']
            df['factor'] = f
            df['open'] = df['open_raw'] * f; df['high'] = df['high_raw'] * f
            df['low'] = df['low_raw'] * f; df['close'] = df['adj_close']
            return df
        except Exception:
            if attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))


def atr_series(df, n):
    pc = df['close'].shift(1)
    tr = pd.concat([df['high'] - df['low'], (df['high'] - pc).abs(),
                    (df['low'] - pc).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()


class Scorer:
    def __init__(self, topix_df, weeks):
        self.topix = topix_df
        self.weeks = weeks
        self.dates = sorted(weeks.keys())

    def credit_std(self, code, price_df):
        s = []
        for d in self.dates:
            v = self.weeks[d].get(code)
            if v and len(v) >= 2:
                s.append((pd.Timestamp(d), float(v[0]), float(v[1])))  # standardized short,long
        if len(s) < 20:
            return 0.0, np.nan, np.nan, False
        s.sort(); last = s[-1]; target = last[0] - pd.Timedelta(days=91)
        past = min(s, key=lambda x: abs((x[0] - target).days))
        if min(past[1], past[2], last[1], last[2]) <= 0:
            return 0.0, np.nan, np.nan, False
        def factor_at(ts):
            idx = price_df.index.get_indexer([pd.Timestamp(ts)], method='nearest')[0]
            return float(price_df['factor'].iloc[idx])
        try:
            fr = np.log(factor_at(last[0]) / factor_at(past[0]))
        except Exception:
            fr = 0.0
        if abs(fr) > 0.02:  # split etc. in window -> neutral
            return 0.0, np.nan, np.nan, True
        ds = float(np.log(last[1] / past[1])); dl = float(np.log(last[2] / past[2]))
        raw = max(ds, 0.0) - max(-dl, 0.0)
        return float(np.clip(raw / 0.5, -1, 1)), ds, dl, False

    def raw_metrics(self, row):
        code = str(row['code'])
        try:
            df = download_recent(f'{code}.T')
        except Exception as e:
            return {'code': code, 'name': row['name'], 'error': f'{type(e).__name__}: {e}'}
        m = df.join(self.topix, how='inner').dropna().sort_index()
        if len(m) < 260:
            return {'code': code, 'name': row['name'], 'error': f'short history {len(m)}'}
        last = m.iloc[-1]; close = m['close']
        price_raw = float(last['close_raw'])
        if not (PRICE_MIN <= price_raw < PRICE_MAX):
            return {'code': code, 'name': row['name'], 'error': f'price out of range {price_raw}'}
        high252 = close.rolling(252).max().iloc[-1]
        dd = float(last['close'] / high252 - 1)
        a5 = float(atr_series(m, 5).iloc[-1]); a20 = float(atr_series(m, 20).iloc[-1])
        ratio = a5 / a20 if a20 else np.nan
        x_con = float(np.interp(ratio, [0.7, 0.9, 1.1, 1.4, 1.7], [1, 0.5, 0, -0.5, -1])) if np.isfinite(ratio) else 0.0
        lower_low = float(m['low'].iloc[-5:].min()) < float(m['low'].iloc[-10:-5].min())
        if lower_low:
            x_con = min(x_con, 0.0)
        high10_prior = float(m['high'].iloc[-11:-1].max()); prev_high = float(m['high'].iloc[-2])
        hi10 = float(m['high'].iloc[-10:].max()); lo10 = float(m['low'].iloc[-10:].min())
        pos = (float(last['close']) - lo10) / (hi10 - lo10) if hi10 > lo10 else 0.5
        x_exp = float(np.clip((pos - 0.5) * 2, -1, 1) * 0.7)
        if last['close'] > high10_prior and last['close'] > prev_high:
            x_exp = min(1.0, x_exp + 0.3)
        sret = float(close.pct_change(20).iloc[-1]); tret = float(m['TOPIX'].pct_change(20).iloc[-1])
        rs = sret - tret
        x_rs = float(np.clip(rs / 0.10, -1, 1))
        rets = close.pct_change().iloc[-20:]; vols = m['volume'].iloc[-20:]
        up = float(vols[rets > 0].sum()); down = float(vols[rets < 0].sum()); tot = float(vols.sum())
        imbalance = (up - down) / tot if tot > 0 else 0.0
        vol_ratio = float(m['volume'].iloc[-5:].mean() / m['volume'].iloc[-20:].mean()) if m['volume'].iloc[-20:].mean() else 1.0
        x_vol = float(0.7 * imbalance + 0.3 * np.clip(vol_ratio - 1, -1, 1))
        x_cr, ds, dl, split = self.credit_std(code, m)
        sma20 = float(close.rolling(20).mean().iloc[-1])
        dev_atr = float((last['close'] - sma20) / a20) if a20 else 0.0
        if dev_atr >= 0:
            x_ma = float(np.clip(1 - (dev_atr - 0.5) / 1.5, -1, 1))
        else:
            x_ma = float(np.clip(1 - (abs(dev_atr) - 0.5) / 2.0, -1, 1))
        turn20 = float((m['close_raw'] * m['volume']).rolling(20).mean().iloc[-1])
        return {
            'code': code, 'name': row['name'], 'sector33': row['sector33'], 'size': row['size'],
            'price': price_raw, 'mcap_oku': float(row['mcap_oku']),
            'date': str(m.index[-1].date()), 'close_adj': float(last['close']),
            'dd252': dd, 'atr_ratio': float(ratio), 'lower_low5': bool(lower_low),
            'x_con': x_con, 'x_exp': x_exp, 'stock20': sret, 'topix20': tret,
            'rs20': float(rs), 'x_rs': x_rs, 'x_vol': x_vol,
            'credit_ds': ds, 'credit_dl': dl, 'x_credit': float(x_cr), 'credit_split': bool(split),
            'dev_atr': dev_atr, 'x_ma': x_ma,
            'turnover20_yen': turn20, 'avg_vol20': float(m['volume'].iloc[-20:].mean()),
        }


def write_html(df, path, updated_label=''):
    def fmt_pct(x): return '' if pd.isna(x) else f"{x*100:.1f}%"
    def fmt_ym(x): return '' if pd.isna(x) else f"{x/1e6:,.0f}"
    cols = [('code', 'コード', 'str'), ('name', '銘柄名', 'str'), ('sector33', '業種', 'str'),
            ('size', '規模', 'str'), ('price', '株価', 'num'), ('mcap_oku', '時価総額(億円)', 'num'),
            ('score', '最終スコア', 'num'),
            ('x_loc', '下落位置', 'num'), ('dd_excess', '業種比下落', 'pct'), ('x_con', '値幅縮小', 'num'),
            ('x_exp', '反転拡大', 'num'), ('x_rs', 'TOPIX相対力', 'num'), ('x_vol', '出来高', 'num'),
            ('x_credit', '信用分解', 'num'), ('x_ma', 'MA乖離', 'num'),
            ('gate', 'ゲート', 'bool'), ('buy_candidate', '購入候補', 'bool'),
            ('turnover20_yen', '売買代金(百万円)', 'ym')]
    gi = [i for i, c in enumerate(cols) if c[0] == 'gate'][0]
    bi = [i for i, c in enumerate(cols) if c[0] == 'buy_candidate'][0]
    headers = ''.join(f'<th data-type="{t}">{html.escape(label)}<span class="arrow"></span></th>' for k, label, t in cols)
    rows_html = []
    for _, r in df.iterrows():
        cells = []
        for k, label, t in cols:
            v = r.get(k)
            if t == 'num':
                dv = '' if pd.isna(v) else str(v)
                disp = '' if pd.isna(v) else (f"{v:,.0f}" if k in ['price', 'mcap_oku'] else f"{v:.3f}")
            elif t == 'pct':
                dv = '' if pd.isna(v) else str(v); disp = fmt_pct(v)
            elif t == 'ym':
                dv = '' if pd.isna(v) else str(v); disp = fmt_ym(v)
            elif t == 'bool':
                dv = str(v); disp = '○' if str(v).lower() == 'true' else '×'
            else:
                dv = str(v); disp = str(v)
            if k == 'code':
                href = f'https://finance.yahoo.co.jp/quote/{html.escape(str(disp), quote=True)}'
                cells.append(f'<td data-v="{html.escape(str(dv), quote=True)}"><a href="{href}" target="_blank" rel="noopener noreferrer">{html.escape(str(disp))}</a></td>')
            else:
                cells.append(f'<td data-v="{html.escape(str(dv), quote=True)}">{html.escape(str(disp))}</td>')
        rows_html.append('<tr>' + ''.join(cells) + '</tr>')
    doc = f'''<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>東証プライム スコア一覧</title><style>body{{font-family:-apple-system,BlinkMacSystemFont,"Hiragino Sans","Noto Sans JP",sans-serif;margin:16px;color:#111827;background:#f9fafb}}h1{{font-size:20px;margin:0 0 4px}}.meta{{color:#6b7280;font-size:13px;margin-bottom:12px}}.controls{{margin:10px 0;display:flex;gap:8px;flex-wrap:wrap;align-items:center}}input[type=search],select{{padding:8px 10px;border:1px solid #d1d5db;border-radius:8px;font-size:14px;background:#fff}}button{{padding:8px 12px;border:1px solid #d1d5db;border-radius:8px;background:#fff;cursor:pointer}}table{{border-collapse:collapse;width:100%;background:#fff;font-size:13px}}th{{position:sticky;top:0;background:#111827;color:#fff;padding:8px 10px;text-align:left;cursor:pointer;white-space:nowrap;z-index:1}}td{{padding:6px 10px;border-bottom:1px solid #e5e7eb;white-space:nowrap}}tr:hover td{{background:#f3f4f6}}a{{color:#2563eb;text-decoration:none}}a:hover{{text-decoration:underline}}th .arrow{{font-size:10px;margin-left:4px}}.wrap{{overflow:auto;max-height:82vh;border:1px solid #e5e7eb;border-radius:10px}}</style></head><body><h1>東証プライム スコア一覧（株価1000〜4500円・時価総額1000億円以上）</h1><div class="meta">全{len(df)}銘柄／更新日時：{updated_label}／列見出しクリックで並び替え／初期表示は購入候補のみ</div><div class="controls"><input id="q" type="search" placeholder="銘柄名・コード・業種で検索"><select id="fmode"><option value="all">すべて</option><option value="gate">ゲート○のみ</option><option value="buy" selected>購入候補のみ</option></select><button onclick="resetSort()">スコア順に戻す</button><span id="count"></span></div><div class="wrap"><table id="t"><thead><tr>{headers}</tr></thead><tbody>{''.join(rows_html)}</tbody></table></div><script>const table=document.getElementById('t');const tbody=table.querySelector('tbody');const rows=[...tbody.querySelectorAll('tr')];const orig=[...rows];const GI={gi},BI={bi};function isNum(s){{return s!==''&&!isNaN(parseFloat(s));}}function sortCol(idx,type,dir){{rows.sort((a,b)=>{{const av=a.children[idx].dataset.v,bv=b.children[idx].dataset.v;let cmp=(type==='num'||type==='pct'||type==='ym')&&isNum(av)&&isNum(bv)?parseFloat(av)-parseFloat(bv):String(av).localeCompare(String(bv),'ja');return cmp*dir;}});rows.forEach(r=>tbody.appendChild(r));document.querySelectorAll('th .arrow').forEach((s,i)=>s.textContent=(i===idx?(dir===1?'▲':'▼'):''));}}let cur=-1,dir=-1;document.querySelectorAll('th').forEach((th,i)=>{{th.addEventListener('click',()=>{{if(cur===i)dir*=-1;else{{cur=i;dir=-1;}}sortCol(i,th.dataset.type||'str',dir);}});}});function resetSort(){{orig.forEach(r=>tbody.appendChild(r));cur=-1;document.querySelectorAll('th .arrow').forEach(s=>s.textContent='');applyFilter();}}function modeOk(r){{const m=document.getElementById('fmode').value;if(m==='gate')return r.children[GI].dataset.v==='True';if(m==='buy')return r.children[BI].dataset.v==='True';return true;}}function applyFilter(){{const q=document.getElementById('q').value.trim();let n=0;rows.forEach(r=>{{const show=modeOk(r)&&(!q||r.textContent.includes(q));r.style.display=show?'':'none';if(show)n++;}});document.getElementById('count').textContent=n+'件';}}document.getElementById('q').addEventListener('input',applyFilter);document.getElementById('fmode').addEventListener('change',applyFilter);applyFilter();</script></body></html>'''
    path.write_text(doc, encoding='utf-8')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--limit', type=int, default=0, help='for smoke tests: only first N candidates')
    ap.add_argument('--skip-snapshot', action='store_true')
    args = ap.parse_args()

    listed = fetch_listed_issues()
    mcaps = fetch_fundamentals()
    listed['mcap_oku'] = listed['code'].map(mcaps)
    universe = listed[listed['mcap_oku'] >= MCAP_MIN_OKU].copy()
    if args.limit:
        universe = universe.head(args.limit)
    print(f'Universe after mcap filter: {len(universe)}', flush=True)

    weeks = fetch_margin_weeks()
    topix_df = download_recent('1305.T')[['close']].rename(columns={'close': 'TOPIX'})
    topix_df.index = pd.to_datetime(topix_df.index).astype('datetime64[ns]')
    scorer = Scorer(topix_df, weeks)

    raw_rows, errors = [], []
    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = {ex.submit(scorer.raw_metrics, r): r for r in universe.to_dict(orient='records')}
        done = 0
        for fut in as_completed(futs):
            done += 1
            try:
                res = fut.result()
            except Exception as e:
                src = futs[fut]; res = {'code': str(src['code']), 'name': src['name'], 'error': str(e)}
            (errors if 'error' in res else raw_rows).append(res)
            if done % 100 == 0:
                print(f'done {done}/{len(universe)} ok={len(raw_rows)} err={len(errors)}', flush=True)

    raw = pd.DataFrame(raw_rows)
    if raw.empty:
        raise RuntimeError(f'No scored stocks. errors={len(errors)}')
    raw = raw[raw['turnover20_yen'] >= TURNOVER_MIN].copy()
    raw['sector_med_dd'] = raw.groupby('sector33')['dd252'].transform('median')
    raw['dd_excess'] = raw['dd252'] - raw['sector_med_dd']
    raw['x_loc'] = np.interp(raw['dd_excess'], [-0.50, -0.35, -0.20, -0.10, 0.0, 0.10, 0.20],
                             [0.30, 0.70, 1.00, 0.50, 0.0, -0.50, -1.00])
    raw['gate_loc'] = (raw['dd252'] <= -0.15) & (raw['dd_excess'] <= -0.05)
    raw['gate'] = raw['gate_loc'] & (raw['atr_ratio'] <= 0.9) & (~raw['lower_low5'])
    raw['_raw_score'] = (0.20 * raw['x_loc'] + 0.15 * raw['x_con'] + 0.20 * raw['x_exp']
                           + 0.05 * raw['x_rs'] + 0.15 * raw['x_vol'] + 0.15 * raw['x_credit'] + 0.10 * raw['x_ma'])
    overall_med = raw['_raw_score'].median()
    sector_med_final = raw.groupby('sector33')['_raw_score'].transform('median')
    raw['score'] = np.clip(raw['_raw_score'] - 0.5 * (sector_med_final - overall_med), -1, 1)
    raw['buy_candidate'] = raw['gate'] & (raw['x_exp'] > 0) & (raw['score'] >= 0.40)
    raw = raw.sort_values('score', ascending=False).reset_index(drop=True)
    raw = raw.drop(columns=['_raw_score', 'sector_med_dd', 'gate_loc'], errors='ignore')

    data_dir = ROOT / 'data'; docs_dir = ROOT / 'docs'
    data_dir.mkdir(parents=True, exist_ok=True); docs_dir.mkdir(parents=True, exist_ok=True)
    raw.to_csv(data_dir / 'scores_latest.csv', index=False)
    if not args.skip_snapshot and not args.limit:
        eval_date = str(raw['date'].iloc[0])
        snap_dir = data_dir / 'snapshots'; snap_dir.mkdir(parents=True, exist_ok=True)
        raw.to_csv(snap_dir / f'{eval_date}.csv', index=False)
    pd.DataFrame(errors).to_csv(data_dir / 'errors_latest.csv', index=False)
    data_date = str(raw['date'].max())
    generated_at = datetime.now(JST)
    updated_label = f"{data_date}（{generated_at:%Y-%m-%d %H:%M} JST 計算）"
    write_html(raw, docs_dir / 'index.html', updated_label)

    summary = {
        'universe_after_filters': int(len(raw)), 'errors': int(len(errors)),
        'data_date': data_date, 'updated_at': generated_at.isoformat(),
        'median_score': float(raw['score'].median()),
        'gate_pass': int(raw['gate'].sum()), 'buy_candidates': int(raw['buy_candidate'].sum()),
    }
    (data_dir / 'summary_latest.json').write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding='utf-8')
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
