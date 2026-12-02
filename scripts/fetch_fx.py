"""从中国外汇交易中心(CFETS)官方接口获取“纳税年度最后一个交易日”的人民币汇率中间价，写入 config/fx_rates.json。

用法:
  python -I scripts/fetch_fx.py --years 2026            # 补充指定年份（已存在则跳过）
  python -I scripts/fetch_fx.py --data <税表目录>        # 自动补充税表中出现、但配置里缺少的年份
  python -I scripts/fetch_fx.py --verify                # 用官方接口复核配置中已有的全部年份
只请求公开汇率数据，不发送任何个人信息。写入后结果固定在 json 中，后续计算不再联网，保证可重复。
"""
import argparse, datetime as dt, json, os, sys, urllib.request, urllib.parse

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FX_PATH = os.path.join(SKILL_DIR, 'config', 'fx_rates.json')
API = 'https://www.chinamoney.com.cn/ags/ms/cm-u-bk-ccpr/CcprHisNew'
NOTICE = 'https://www.chinamoney.org.cn/chinese/ccprnoticecontent/index.html?searchDate={date}'


def year_end_rate(year):
    if dt.date.today() <= dt.date(year, 12, 31):
        raise SystemExit(f'{year} 年尚未结束，年末中间价还未公布')
    q = urllib.parse.urlencode(dict(startDate=f'{year}-12-15', endDate=f'{year}-12-31', currency='USD/CNY,HKD/CNY', pageNum=1, pageSize=20))
    req = urllib.request.Request(f'{API}?{q}', headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.load(r)
    order = d['data']['searchlist']
    recs = sorted(d['records'], key=lambda x: x['date'])
    if not recs:
        raise SystemExit(f'{year} 年12月没有查到中间价记录')
    last = recs[-1]                       # 当年最后一个公布日（12-31 非工作日时为之前最近一日）
    v = dict(zip(order, last['values']))
    return {'date': last['date'], 'USD_CNY': float(v['USD/CNY']), 'HKD_CNY': float(v['HKD/CNY']),
            'source': NOTICE.format(date=last['date']), 'api': f'{API}?{q}',
            'fetched': dt.date.today().isoformat()}


def load():
    with open(FX_PATH, encoding='utf-8') as f:
        return json.load(f)


def save(fx):
    meta = {k: v for k, v in fx.items() if k.startswith('_')}
    years = {k: fx[k] for k in sorted(k for k in fx if not k.startswith('_'))}
    with open(FX_PATH, 'w', encoding='utf-8') as f:
        json.dump({**meta, **years}, f, ensure_ascii=False, indent=2)
        f.write('\n')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--years', nargs='*', type=int, default=[])
    ap.add_argument('--data')
    ap.add_argument('--verify', action='store_true')
    a = ap.parse_args()
    fx = load()
    if a.verify:
        bad = 0
        for y in sorted(int(k) for k in fx if not k.startswith('_')):
            got = year_end_rate(y); have = fx[str(y)]
            ok = got['date'] == have['date'] and abs(got['USD_CNY'] - have['USD_CNY']) < 1e-9 and abs(got['HKD_CNY'] - have['HKD_CNY']) < 1e-9
            bad += not ok
            print(f'{y}: 配置 {have["date"]} {have["USD_CNY"]}/{have["HKD_CNY"]}  官方 {got["date"]} {got["USD_CNY"]}/{got["HKD_CNY"]}  {"一致" if ok else "不一致!"}')
        sys.exit(1 if bad else 0)
    years = set(a.years)
    if a.data:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import futu_io
        years |= set(futu_io.discover(a.data)['annual'])
    for y in sorted(years):
        if str(y) in fx:
            continue
        fx[str(y)] = year_end_rate(y)
        print(f'新增 {y}: {fx[str(y)]["date"]} USD/CNY={fx[str(y)]["USD_CNY"]} HKD/CNY={fx[str(y)]["HKD_CNY"]}  来源 {fx[str(y)]["source"]}')
    save(fx)


if __name__ == '__main__':
    main()
