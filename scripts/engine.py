"""逐笔重建持仓成本（移动加权平均），按年统计已实现盈亏与各类资金收支。

输入：从开户年起连续的富途“年度账单” xlsx。
任何无法识别的资金流水 / 资产进出、任何年末持仓与账单不一致，都会抛出 EngineError，绝不静默跳过。
"""
import re, copy, datetime as dt
from collections import defaultdict

CAT = {'证券': '股票/ETF', '期权': '期权', '期货': '期货', '基金': '基金', '债券': '债券'}
# 期货合约乘数，仅用于统计“名义成交金额”（盈亏直接取账单“变动金额”，与乘数无关）
FUT_MULT = {'ES': 50, 'MES': 5, 'NQ': 20, 'MNQ': 2, 'YM': 5, 'MYM': 0.5, 'RTY': 50, 'M2K': 5,
            'CL': 1000, 'MCL': 100, 'GC': 100, 'MGC': 10, 'SI': 5000, 'HSI': 50, 'MHI': 10, 'HHI': 50, 'MCH': 10}
CASH_LIKE = re.compile(r'^888\d+$')   # 持仓页中的 888xxxx 行：货币基金自动申赎的在途资金，视同现金

# 资金流水分类规则：按顺序匹配 (分类, 正则, 适用的“类型”字段)；类型为 None 表示不限。
CASH_RULES = [
    ('外部出入金', r'Deposit from Futu|Withdrawal to Futu', None),
    ('内部划转', r'TRANSFER (TO|FROM)|INTER-ACCOUNT|Account Upgrade|IPO Application Amount|IPO Refund', None),
    ('融券代付股息', r'SHORTSELL DIVIDENDS', None),
    ('股息预扣税', r'(?i)WITHHOLDING TAX|Tax Reversal', None),
    ('股息(税前)', r'(?i)DIVIDENDS', None),
    ('利息-股票借出收益', r'Stock Yield', None),
    ('利息-债券票息', r'BOND COUPON', None),
    ('债券到期本金', r'Bond Maturity', None),
    ('其他收入-平台奖励券', r'Coupon Deposit', None),
    ('费用-融资利息', r'Interest for Month|Interest In ', None),
    ('费用-融券费', r'Loan Fees', None),
    ('费用-债券托管/买入费', r'Bond custodian|BOND BUY FEE', None),
    ('股票交易-印花税退回', r'Securities Borrowing Stamp Back', None),
    ('期权现金交割', r'Opt (EXE|ASS)-C-', None),
    ('费用-其他', r'ADR Fee|IRO Registration|IPO Application Handling|Fast Redemption|General Meeting', None),
]
EXTERNAL_BLANK_TYPES = {'资金进出', '出入金'}       # 备注为空的这两类 = 银行出入金
INTERNAL_TYPES = {'账户升级', '账户间货币互转'}
OPT_CLOSE = re.compile(r'Option Expiration|Option Exercise|Option Assignment|Opt (EXP|EXE|ASS)-')


KNOWN_SHEETS = {'账户信息', '证券-持仓总览', '证券-资金总览', '证券-交易流水', '证券-资产进出', '证券-资金进出',
                '期货-持仓总览', '期货-资金总览', '期货-交易明细', '期货-资产进出', '期货-资金进出'}


class EngineError(Exception):
    pass


def classify_cash(typ, rem):
    rem = rem or ''
    if rem == '' and typ in EXTERNAL_BLANK_TYPES or typ == '出入金':
        return '外部出入金'
    if typ in INTERNAL_TYPES:
        return '内部划转'
    for cls, pat, t in CASH_RULES:
        if (t is None or t == typ) and re.search(pat, rem):
            return cls
    return None


def parse_time(s):
    s = str(s)
    if len(s) == 8 and s.isdigit():
        # 资产进出只有（美东）日期，放在次日 08:00 HKT，排在当日美股时段的成交之后
        return dt.datetime.strptime(s, '%Y%m%d') + dt.timedelta(days=1, hours=8)
    return dt.datetime.strptime(s[:19], '%Y-%m-%d %H:%M:%S')


class Book:
    def __init__(self):
        self.pos = {}                                   # sym -> [qty, cost(累计付出现金，带符号), cat, ccy]
        self.realized = defaultdict(float)              # (year, cat, ccy) -> 已实现盈亏
        self.realized_sym = defaultdict(float)          # (year, cat, ccy, sym)
        self.realized_bj = defaultdict(float)           # (北京时间年份, cat, ccy)：仅成交类事件，用于年度归属差异提示

    def apply(self, y, sym, cat, ccy, dq, cash, bj_year=None):
        q, c, _, _ = self.pos.get(sym, [0.0, 0.0, cat, ccy])
        pnl = 0.0
        if q == 0 or (q > 0) == (dq > 0):               # 开仓/加仓
            q, c = q + dq, c - cash
        else:                                           # 减仓/平仓（可能反手）
            close = min(abs(dq), abs(q))
            frac = close / abs(dq)
            basis = c * close / abs(q)
            pnl = cash * frac - basis
            c -= basis
            q = q + dq * frac
            if abs(q) < 1e-6:
                q, c = 0.0, 0.0
            rest = abs(dq) - close
            if rest > 1e-9:
                q = dq / abs(dq) * rest
                c = -cash * (1 - frac)
        if pnl:
            self.realized[(y, cat, ccy)] += pnl
            self.realized_sym[(y, cat, ccy, sym)] += pnl
            self.realized_bj[(bj_year or y, cat, ccy)] += pnl
        self.pos[sym] = [q, c, cat, ccy]


def _pair_transfers(rows):
    """自有账户间迁移：同代码、同数量(绝对值)、一进一出、7日内 → 成对忽略。"""
    cand = [i for i, r in enumerate(rows)
            if not OPT_CLOSE.search(r['备注']) and 'Split' not in r['备注'] and 'Gift Stock' not in r['备注']
            and r['类型'] not in ('到期退出', '债券到期退出')]
    used = set()
    for i in cand:
        if i in used:
            continue
        a = rows[i]
        for j in cand:
            if j <= i or j in used:
                continue
            b = rows[j]
            if (a['代码名称'] == b['代码名称'] and abs(abs(a['数量']) - abs(b['数量'])) < 1e-6
                    and {a['方向'].upper(), b['方向'].upper()} == {'IN', 'OUT'}
                    and abs((parse_time(a['日期']) - parse_time(b['日期'])).days) <= 7):
                used |= {i, j}
                break
    return used


def run(statements):
    """statements: {year: {sheet: DataFrame}}，年份必须连续。"""
    years = sorted(statements)
    bk = Book()
    cash_flow = defaultdict(float)
    turn = defaultdict(lambda: [0, 0.0, 0.0, 0.0])      # (y,cat,ccy) -> [成交条数, 买入额, 卖出额, 费用]
    cash_items, gifts, snaps, hold_check, unrealized_inputs = [], [], {}, {}, {}

    first = statements[years[0]]['证券-持仓总览']
    if len(first) and (first['时期类型'] == '期初').any():
        raise EngineError(f'{years[0]} 年账单有期初持仓，无法得知其成本。请补充更早年份的年度账单，直到开户年。')

    for y in years:
        s = statements[y]
        unknown = set(s) - KNOWN_SHEETS
        if unknown:
            raise EngineError(f'{y} 年度账单出现未支持的工作表 {unknown}，需先分析其含义再扩展程序')
        if len(s['期货-资产进出']):
            raise EngineError(f'{y} 期货-资产进出有记录（交割/转仓等），当前版本未支持，需扩展程序')
        t = s['证券-交易流水']
        if len(t):
            bad = (t['变动金额'] - (t['成交金额'] - t['总费用'])).abs() > 0.011
            if bad.any():
                raise EngineError(f'{y} 交易流水“变动金额≠成交金额-总费用”的行: {t[bad].head().to_dict("records")}')
        ev = []
        for r in s['证券-交易流水'].to_dict('records'):
            ev.append((parse_time(r['成交时间']), 0, 'T', r))
        for r in s['期货-交易明细'].to_dict('records'):
            ev.append((parse_time(r['成交时间']), 0, 'F', r))
        arows = [dict(r, 备注=r.get('备注') or '') for r in s['证券-资产进出'].to_dict('records')]
        paired = _pair_transfers(arows)
        for i, r in enumerate(arows):
            if i not in paired:
                ev.append((parse_time(r['日期']), 1, 'A', r))
        ev.sort(key=lambda e: (e[0], e[1]))             # 稳定排序：同一时间保持账单原顺序

        split_buf = {}
        for when, _, kind, r in ev:
            if kind == 'T':
                cat = CAT.get(r['品类'])
                if cat is None:
                    raise EngineError(f'{y} 未知品类: {r}')
                sym, ccy, dq, cash = r['代码名称'], r['币种'], r['数量/面值'], r['变动金额']
                if cat == '期权' and not re.search(r'\d{6}[CP]\d+$', sym):
                    raise EngineError(f'{y} 无法识别的期权代码: {sym}')
                bk.apply(y, sym, cat, ccy, dq, cash, when.year)
                cash_flow[(y, ccy)] += cash
                tv = turn[(y, cat, ccy)]
                tv[0] += 1; tv[1 if dq > 0 else 2] += abs(r['成交金额']); tv[3] += r['总费用']
            elif kind == 'F':
                # 期货：开仓行变动金额=-费用，平仓行=已实现盈亏-费用（逐日盯市，直接累加）
                ccy, v = r['币种'], r['变动金额']
                bk.realized[(y, '期货', ccy)] += v
                bk.realized_sym[(y, '期货', ccy, r['合约内容'])] += v
                bk.realized_bj[(when.year, '期货', ccy)] += v
                cash_flow[(y, ccy)] += v
                root = re.match(r'[A-Z]+', r['合约内容']).group(0)
                if root not in FUT_MULT:
                    raise EngineError(f'期货合约 {r["合约内容"]} 缺少乘数，请在 engine.FUT_MULT 中补充')
                tv = turn[(y, '期货', ccy)]
                tv[0] += 1; tv[1 if r['数量'] > 0 else 2] += abs(r['数量']) * r['价格'] * FUT_MULT[root]; tv[3] += r['总费用']
            else:
                sym, rem, typ, qty = r['代码名称'], r['备注'], r['类型'], r['数量']
                cat = CAT.get(r['品类'])
                if typ == '多空反转平仓':
                    continue                             # 成对出现且数量相等，净额为0（未被配对时也安全）
                if 'Split' in rem:
                    split_buf.setdefault(sym, []).append(qty)
                    if len(split_buf[sym]) == 2:
                        q, c, ct, cc = bk.pos[sym]
                        bk.pos[sym] = [q + sum(split_buf.pop(sym)), c, ct, cc]   # 拆/合股：数量变，总成本不变
                    continue
                if 'Gift Stock' in rem:
                    ccy = r['币种'] if r['币种'] in ('USD', 'HKD') else ('HKD' if r['交易所/市场'] == 'SEHK' else 'USD')
                    bk.apply(y, sym, cat, ccy, qty, 0.0)
                    gifts.append((y, sym, qty, ccy))
                    continue
                if typ in ('到期退出', '债券到期退出'):
                    bk.apply(y, sym, cat, bk.pos[sym][3], -bk.pos[sym][0], 0.0)   # 到期本金在资金流水中计入
                    continue
                if cat == '期权' and OPT_CLOSE.search(rem):
                    if sym not in bk.pos or bk.pos[sym][0] == 0:
                        raise EngineError(f'{y} 期权到期/行权但无持仓: {sym} {qty} {rem}')
                    q = bk.pos[sym][0]
                    dq = -q if abs(qty) >= abs(q) - 1e-9 else (abs(qty) if q < 0 else -abs(qty))
                    bk.apply(y, sym, cat, bk.pos[sym][3], dq, 0.0)   # 按0价平仓；实物交割的正股在交易流水中另有成交
                    continue
                raise EngineError(f'{y} 无法处理的资产进出（未配对的转入/转出需提供成本）: {r}')
        if split_buf:
            raise EngineError(f'{y} 拆合股记录不成对: {split_buf}')

        for sheet in ('证券-资金进出', '期货-资金进出'):
            for r in s[sheet].to_dict('records'):
                typ, ccy, amt, rem = r['类型'], r['币种'], r['变动金额'], r.get('备注') or ''
                cls = classify_cash(typ, rem)
                if cls is None:
                    raise EngineError(f'{y} 无法分类的资金流水，请在 engine.CASH_RULES 中补充规则: {r}')
                cash_items.append(dict(年度=y, 日期=r['日期'], 账户=r['账户名称'], 币种=ccy, 分类=cls, 金额=amt, 备注=rem))
                cash_flow[(y, ccy)] += amt
                if cls == '期权现金交割':
                    bk.realized[(y, '期权', ccy)] += amt
                    bk.realized_sym[(y, '期权', ccy, re.search(r'-C-(\w+?)-', rem).group(1))] += amt
                    bk.realized_bj[(y, '期权', ccy)] += amt
                elif cls == '债券到期本金':
                    bk.realized[(y, '债券', ccy)] += amt
                    bk.realized_sym[(y, '债券', ccy, '到期本金')] += amt
                elif cls == '股票交易-印花税退回':
                    bk.realized[(y, '股票/ETF', ccy)] += amt
                    bk.realized_sym[(y, '股票/ETF', ccy, '印花税退回')] += amt
                    bk.realized_bj[(y, '股票/ETF', ccy)] += amt

        # ---- 年末持仓逐只核对 ----
        h = s['证券-持仓总览']
        end = h[h['时期类型'] == '期末'] if len(h) else h
        want = defaultdict(float)
        for r in end.to_dict('records'):
            if not CASH_LIKE.match(str(r['代码名称'])):
                want[r['代码名称']] += r['数量/面值']
        have = {k: v[0] for k, v in bk.pos.items() if abs(v[0]) > 1e-6}
        diffs = [(k, want.get(k, 0), have.get(k, 0)) for k in sorted(set(want) | set(have), key=str)
                 if abs(want.get(k, 0) - have.get(k, 0)) > 1e-4]
        if diffs:
            raise EngineError(f'{y} 年末持仓与账单不一致 (代码, 账单数量, 重建数量): {diffs}')
        fh = s['期货-持仓总览']
        if len(fh) and (fh['时期类型'] == '期末').any():
            raise EngineError(f'{y} 年末有未平仓期货，当前版本未支持期货浮盈核算')
        hold_check[y] = len(want)
        snaps[y] = copy.deepcopy(bk.pos)

    return dict(years=years, realized=dict(bk.realized), realized_sym=dict(bk.realized_sym),
                realized_bj=dict(bk.realized_bj), cash_items=cash_items, cash_flow=dict(cash_flow),
                turn={k: list(v) for k, v in turn.items()}, snaps=snaps, hold_check=hold_check, gifts=gifts)
