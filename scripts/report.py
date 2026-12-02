"""基于 engine 结果生成：表1(境外财产转让所得) / 表2(境外利息、股息、红利所得) / 税额测算 / 核对 / 汇率说明。

单位统一为美元；港币按“年末人民币中间价交叉”折美元：USD/HKD = USD_CNY ÷ HKD_CNY。
"""
import re, hashlib
from collections import defaultdict
import pandas as pd
from pypdf import PdfReader

FLOW = {'外部出入金', '内部划转'}
IN_REALIZED = {'期权现金交割', '债券到期本金', '股票交易-印花税退回'}   # 已在 engine.realized 中计入的资金流水
FEE_CLS = ['费用-融资利息', '费用-融券费', '融券代付股息', '费用-债券托管/买入费', '费用-其他']
EXTRA_ITEMS = {   # policy 键 -> (来源, 取数键)
    '基金赎回盈亏': ('realized', '基金'),
    '平台奖励券': ('cash', ['其他收入-平台奖励券']),
    '账户费用': ('cash', FEE_CLS),
    '债券差价': ('realized', '债券'),
}
HARD, REF = '必须', '参考'


def asset_how(pl, tp, rem):
    if re.search(r'Option Expiration|Opt EXP-', rem): return '期权到期(按0价平仓)'
    if re.search(r'Option Exercise|Option Assignment|Opt (EXE|ASS)-P-', rem): return '期权行权/指派(按0价平仓,正股在交易流水)'
    if re.search(r'Opt (EXE|ASS)-C-', rem): return '期权现金交割(现金见资金进出)'
    if 'Account Upgrade' in rem or tp == '账户升级' or (tp == '资产进出' and rem == ''): return '自有账户间迁移(成对忽略)'
    if tp == '多空反转平仓': return '多空反转(成对忽略)'
    if 'DTC' in rem: return 'DTC转入转出(成对忽略)'
    if 'Gift Stock' in rem: return '赠股(0成本入账)'
    if 'Split' in rem: return '拆合股(数量变,成本不变)'
    if '到期' in tp: return '债券到期(平仓,本金见资金进出)'
    return '?未知'


class Report:
    def __init__(self, eng, stmts, files, fx, policy, adjustments, io):
        self.e, self.s, self.files, self.fx, self.pol, self.adj, self.io = eng, stmts, files, fx, policy, adjustments, io
        self.years = eng['years']
        self.CI = pd.DataFrame(eng['cash_items'], columns=['年度', '日期', '账户', '币种', '分类', '金额', '备注'])
        self.checks = []
        bad = set(self.CI.币种) - {'USD', 'HKD'}
        bad |= {k[2] for k in eng['realized']} - {'USD', 'HKD'}
        if bad:
            raise ValueError(f'出现未支持的币种 {bad}：需在 fx_rates.json 增加对应中间价并扩展 to_usd')
        for y in self.years:
            if str(y) not in fx:
                raise ValueError(f'config/fx_rates.json 缺少 {y} 年的人民币汇率中间价：运行 scripts/fetch_fx.py --years {y} 自动获取，或查官方公告手工补充')
        for k, v in [(k, policy[k]) for k in EXTRA_ITEMS] + [(f'基金代码覆盖.{c}', v) for c, v in policy.get('基金代码覆盖', {}).items()]:
            if v not in ('一', '二', '不计'):
                raise ValueError(f'policy.{k} 只能是 一/二/不计')
        if policy.get('境外预扣税', '抵免') not in ('抵免', '净额'):
            raise ValueError('policy.境外预扣税 只能是 抵免/净额')

    # ---------- 工具 ----------
    def rate(self, y):
        return self.fx[str(y)]['USD_CNY'] / self.fx[str(y)]['HKD_CNY']   # 1 USD = ? HKD

    def usd(self, v, ccy, y):
        return v if ccy == 'USD' else v / self.rate(y)

    def check(self, name, expect, actual, tol, note='', level=HARD):
        ok = abs(actual - expect) <= tol
        self.checks.append(dict(级别=level, 核对项=name, 期望值=round(expect, 2), 计算值=round(actual, 2),
                                差额=round(actual - expect, 2), 容差=round(tol, 2), 结果='通过' if ok else '不通过', 说明=note))

    def ci(self, y, cls):
        d = self.CI[self.CI.年度 == y]
        return d[d.分类.isin(cls if isinstance(cls, list) else [cls])]

    def cash_sum(self, y, cls):
        return sum(self.usd(r.金额, r.币种, y) for r in self.ci(y, cls).itertuples())

    def stmt_end_cash(self, y):
        """账单期末现金(含期货)；资金总览完全没有期末行的年份返回 None（无法核对）。"""
        rows = [df[df['时期类型'] == '期末'] for df in (self.s[y]['证券-资金总览'], self.s[y]['期货-资金总览']) if len(df)]
        rows = [r for r in rows if len(r)]
        if not rows:
            return None
        return pd.concat(rows).groupby('币种')['金额'].sum().to_dict()

    def end_holdings(self, y):
        h = self.s[y]['证券-持仓总览']
        return h[h['时期类型'] == '期末'] if len(h) else h

    # ---------- 现金滚算、推算调整、权益恒等式 ----------
    def reconcile(self):
        e = self.e
        roll, self.roll = defaultdict(float), {}
        for y in self.years:
            for (yy, k), v in e['cash_flow'].items():
                if yy == y: roll[k] += v
            self.roll[y] = dict(roll)
        cash888 = {}
        for y in self.years:
            h = self.end_holdings(y)
            c = h[h['代码名称'].astype(str).str.match(r'^888\d+$')] if len(h) else h
            cash888[y] = c.groupby('币种')['市值'].sum().to_dict() if len(c) else {}
        known = {y: self.stmt_end_cash(y) for y in self.years}
        resid = {y: {k: self.roll[y].get(k, 0) - known[y].get(k, 0) - cash888[y].get(k, 0) for k in ('USD', 'HKD')}
                 for y in self.years if known[y] is not None}
        # 推算型调整（如买债垫付应计利息）：amount=auto 时取“该年之后首个可核对年份残差 - 该年之前最后一个可核对年份残差”
        self.adj_amt = []
        for a in self.adj:
            k = a.get('currency', 'USD')
            if a['amount'] == 'auto':
                after = [y for y in sorted(resid) if y >= a['cash_year']]
                before = [y for y in sorted(resid) if y < a['cash_year']]
                if not after:
                    raise ValueError(f'调整 {a} 之后没有可核对现金的年份，无法自动推算')
                amt = resid[after[0]][k] - (resid[before[-1]][k] if before else 0.0)
            else:
                amt = float(a['amount'])
            self.adj_amt.append(dict(a, currency=k, value=round(amt, 2)))
        def adj_to(y, k):
            return sum(a['value'] for a in self.adj_amt if a['cash_year'] <= y and a['currency'] == k)
        for y, r in resid.items():
            for k in ('USD', 'HKD'):
                if abs(self.roll[y].get(k, 0)) + abs(known[y].get(k, 0)) > 0.005:
                    self.check(f'{y} 期末现金{k}: 流水滚算 - 推算调整 vs 账单现金(+888在途行)', known[y].get(k, 0) + cash888[y].get(k, 0),
                               self.roll[y].get(k, 0) - adj_to(y, k), 0.5,
                               '不通过说明有账单未列示的现金收支：先排查是否买入债券时支付应计利息等，再在 adjustments.json 登记')
        # 权益恒等式
        prevE, prevU = defaultdict(float), defaultdict(float)
        self.eq = {}
        for y in self.years:
            h = self.end_holdings(y)
            h = h[~h['代码名称'].astype(str).str.match(r'^888\d+$')] if len(h) else h
            mv = h.groupby('币种')['市值'].sum().to_dict() if len(h) else {}
            mv_sym = h.groupby('代码名称')['市值'].sum().to_dict() if len(h) else {}
            unr = defaultdict(float)
            for sym, (q, c, cat, ccy) in e['snaps'][y].items():
                if abs(q) > 1e-6: unr[ccy] += mv_sym[sym] - c
            d = self.CI[self.CI.年度 == y]
            for k in ('USD', 'HKD'):
                E = self.roll[y].get(k, 0) - adj_to(y, k) + mv.get(k, 0)
                flows = d[(d.币种 == k) & d.分类.isin(FLOW)].金额.sum()
                total = E - prevE[k] - flows
                items = sum(v for (yy, c, cc), v in e['realized'].items() if yy == y and cc == k) + \
                        d[(d.币种 == k) & ~d.分类.isin(FLOW | IN_REALIZED)].金额.sum() - \
                        sum(a['value'] for a in self.adj_amt if a['cash_year'] == y and a['currency'] == k) + unr[k] - prevU[k]
                if abs(E) + abs(total) + abs(prevE[k]) > 0.005:
                    self.check(f'{y} 权益恒等式 {k}: 期末-期初-净转入 = 已实现+收支+浮盈变动', total, items, 0.01,
                               f'期初{prevE[k]:,.2f} 期末{E:,.2f} 净转入{flows:,.2f} 浮盈变动{unr[k] - prevU[k]:,.2f}')
                self.eq[(y, k)] = dict(期末权益=E, 总盈亏=total, 浮盈变动=unr[k] - prevU[k], 期末浮盈=unr[k])
                prevE[k], prevU[k] = E, unr[k]
            self.check(f'{y} 期末持仓逐只一致(共{e["hold_check"][y]}个代码)', 0, 0, 0, '引擎内已强制校验，不一致会直接报错')

    # ---------- 取数 ----------
    def realized_usd(self, y, cat):
        return sum(self.usd(v, cc, y) for (yy, c, cc), v in self.e['realized'].items() if yy == y and c == cat)

    def part_of(self, key, sym=None):
        if key == '基金赎回盈亏' and sym is not None:
            return self.pol.get('基金代码覆盖', {}).get(str(sym), self.pol[key])
        return self.pol[key]

    def parts(self, key):
        p = {self.pol[key]}
        if key == '基金赎回盈亏':
            p |= set(self.pol.get('基金代码覆盖', {}).values())
        return p

    def extra_value(self, y, key, part):
        """返回 (计入该部分的金额, 未计入的亏损)。"""
        src, k = EXTRA_ITEMS[key]
        if src == 'cash':
            return (self.cash_sum(y, k) if self.part_of(key) == part else 0.0), 0.0
        groups = defaultdict(float)
        for (yy, c, cc, s), v in self.e['realized_sym'].items():
            if yy == y and c == k and self.part_of(key, s) == part:
                groups[s if k == '基金' else '债券'] += self.usd(v, cc, y)   # 债券：到期本金与成本分属不同明细键，按年合并
        vals = list(groups.values())
        if part == '二':   # 二部分(股息红利利息)：亏损不得冲抵，按“年度×代码”只取盈利，亏损另列
            return sum(v for v in vals if v > 0), sum(v for v in vals if v < 0)
        return sum(vals), 0.0

    def hk_notes(self, y):
        notes = []
        for (yy, c, cc), v in sorted(self.e['realized'].items()):
            if yy == y and cc == 'HKD' and abs(v) > 0.004: notes.append(f'{c} HKD {v:,.2f}')
        d = self.ci(y, list(set(self.CI.分类) - FLOW - IN_REALIZED))
        for cls, v in d[d.币种 == 'HKD'].groupby('分类').金额.sum().items():
            if abs(v) > 0.004: notes.append(f'{cls} HKD {v:,.2f}')
        return notes

    # ---------- 表 ----------
    def build_tables(self):
        P, e, turn = self.pol, self.e, self.e['turn']
        p1x = [k for k in EXTRA_ITEMS if '一' in self.parts(k)]
        p2x = [k for k in EXTRA_ITEMS if '二' in self.parts(k)]
        t1, t2, oth = [], [], []
        def tv(y, cat):
            n = a = 0.0
            for ccy in ('USD', 'HKD'):
                v = turn.get((y, cat, ccy))
                if v: n += v[0]; a += self.usd(v[1] + v[2], ccy, y)
            return int(n), a
        for y in self.years:
            r = {'年份': y, 'USD/HKD折算率': round(self.rate(y), 4)}
            total = 0.0
            for cat, col in [('股票/ETF', '股票及ETF'), ('期权', '期权'), ('期货', '期货')]:
                r[col] = self.realized_usd(y, cat); total += r[col]
            for k in p1x:
                r[k] = self.extra_value(y, k, '一')[0]; total += r[k]
            r['合计'] = total
            cats = ['股票/ETF', '期权', '期货']   # 北京时间归集参考只针对交易类
            bj = sum(self.usd(v, cc, y) for (yy, c, cc), v in e['realized_bj'].items() if yy == y and c in cats)
            us = sum(self.usd(v, cc, y) for (yy, c, cc), v in e['realized'].items() if yy == y and c in cats)
            r['合计(按北京时间归集,参考)'] = total - us + bj
            for cat, col in [('股票/ETF', '股票'), ('基金', '基金'), ('期权', '期权'), ('期货', '期货')]:
                n, a = tv(y, cat)
                r[f'{col}_笔数'], r[f'{col}_成交金额'] = n, a
            r['费用及奖励券_笔数'] = len(self.ci(y, FEE_CLS + ['其他收入-平台奖励券']))
            r['合计_笔数'] = sum(r[f'{c}_笔数'] for c in ('股票', '基金', '期权', '期货'))
            r['合计_成交金额'] = sum(r[f'{c}_成交金额'] for c in ('股票', '基金', '期权', '期货'))
            r['非美元说明'] = '；'.join(self.hk_notes(y))
            t1.append(r)

            div, cpn, lend, wht = (self.ci(y, c) for c in ('股息(税前)', '利息-债券票息', '利息-股票借出收益', '股息预扣税'))
            r2 = {'年份': y, '股息及红利(税前)': self.cash_sum(y, '股息(税前)'), '债券票息(税前)': self.cash_sum(y, '利息-债券票息'),
                  '借券利息收入': self.cash_sum(y, '利息-股票借出收益')}
            for k in p2x:
                pos, neg = self.extra_value(y, k, '二')
                r2[k] = pos
                if neg: oth.append(dict(年份=y, 项目=f'{k}亏损', 金额=neg, 说明='利息、股息、红利所得不得以亏损冲抵，单独列示，未计入两表'))
            r2['税前合计'] = sum(v for kk, v in r2.items() if kk != '年份')
            r2['境外已扣税(含退税冲回)'] = self.cash_sum(y, '股息预扣税')
            r2['减:买债垫付应计利息'] = -sum(a['value'] for a in self.adj_amt if a['income_year'] == y and a['type'] == 'bond_accrued_interest')
            r2['实际到手'] = r2['税前合计'] + r2['境外已扣税(含退税冲回)'] + r2['减:买债垫付应计利息']
            r2.update({'股息笔数': len(div), '票息笔数': len(cpn), '借券利息笔数': len(lend), '扣税/退税笔数': len(wht)})
            t2.append(r2)

            for k in EXTRA_ITEMS:
                if '不计' in self.parts(k):
                    v = self.extra_value(y, k, '不计')[0]
                    if abs(v) > 0.004: oth.append(dict(年份=y, 项目=k, 金额=v, 说明='按 policy 不计入两部分'))
            gq = defaultdict(float)
            for (gy, sym, q, ccy) in self.e['gifts']:
                if gy == y: gq[(sym, ccy)] += q
            for (sym, ccy), q in sorted(gq.items()):
                oth.append(dict(年份=y, 项目=f'赠股 {sym} {q:g}股({ccy})', 金额=0.0, 说明='按0成本入账，卖出盈亏已含在表1'))
            ue = sum(self.usd(self.eq[(y, k)]['浮盈变动'], k, y) for k in ('USD', 'HKD'))
            uc = sum(self.usd(self.eq[(y, k)]['期末浮盈'], k, y) for k in ('USD', 'HKD'))
            oth.append(dict(年份=y, 项目='年末持仓浮动盈亏变动(未实现)', 金额=ue, 说明=f'年末累计浮盈 {uc:,.2f}，未实现不计税'))
        self.T1 = pd.DataFrame(t1).round(2)
        self.T2 = pd.DataFrame(t2).round(2)
        self.OTH = pd.DataFrame(oth, columns=['年份', '项目', '金额', '说明']).round(2)
        self.p1x, self.p2x = p1x, p2x

    def build_tax(self):
        rate, rows = self.pol['tax_rate'], []
        for y in self.years:
            a = self.T1[self.T1.年份 == y].iloc[0]; b = self.T2[self.T2.年份 == y].iloc[0]
            r = {'年份': y, '一_所得': a['合计'], '一_应纳税': max(a['合计'], 0) * rate}
            net = self.pol.get('境外预扣税', '抵免') == '净额'
            div = b['股息及红利(税前)'] + (b['境外已扣税(含退税冲回)'] if net else 0)
            items = {('股息及红利(扣预扣后净额)' if net else '股息及红利(税前)'): div, '债券票息(扣垫付应计利息)': b['债券票息(税前)'] + b['减:买债垫付应计利息'],
                     '借券利息': b['借券利息收入'], **{k: b[k] for k in self.p2x}}
            for k, v in items.items():
                r[f'二_{k}_所得'] = v; r[f'二_{k}_税额'] = max(v, 0) * rate
            base2 = sum(items.values())
            r['二_合计所得'] = base2; r['二_应纳税'] = max(base2, 0) * rate
            # 境外已缴税抵免：美国股息预扣，以该项按中国税法计算的应纳税额为限（比“分国不分项”限额更保守）
            # 净额口径：被预扣部分未到手、不计入所得，因而也不再抵免
            r['二_减:境外已扣税抵免'] = 0.0 if net else -min(-b['境外已扣税(含退税冲回)'], max(b['股息及红利(税前)'], 0) * rate)
            r['二_抵免后应补税'] = r['二_应纳税'] + r['二_减:境外已扣税抵免']
            r['全年应纳税(抵免前)'] = r['一_应纳税'] + r['二_应纳税']
            r['全年应补税(抵免后)'] = r['一_应纳税'] + r['二_抵免后应补税']
            rows.append(r)
            self.check(f'{y} 税额: 二部分各项税额之和 = 合计所得×税率', r['二_应纳税'],
                       sum(r[f'二_{k}_税额'] for k in items), 0.02, '各项均非负时应相等', REF)
        T = pd.DataFrame(rows)
        T.loc[len(T)] = {'年份': '合计', **{k: T[k].sum() for k in T.columns if k != '年份'}}
        self.TAX = T.round(2)

    # ---------- 外部核对 ----------
    def cross_checks(self):
        e = self.e
        for y in self.years:
            for cat in ('股票/ETF', '期权', '期货', '基金', '债券'):
                a = self.realized_usd(y, cat)
                b = sum(self.usd(v, cc, y) for (yy, c, cc, s), v in e['realized_sym'].items() if yy == y and c == cat)
                if abs(a) + abs(b) > 0.005:
                    self.check(f'{y} {cat} 已实现 = 按标的明细合计', a, b, 0.02)
            a = self.T1[self.T1.年份 == y].iloc[0]
            if '账户费用' in self.p1x:
                fr = self.ci(y, FEE_CLS)
                self.check(f'{y} 表1 账户费用 = 资金流水逐笔合计({len(fr)}笔)', a['账户费用'], self.cash_sum(y, FEE_CLS), 0.02)
            # 年度归属：券商按美东交易日；若按北京时间归集，差异如下（参考）
            cats = ['股票/ETF', '期权', '期货']
            bj = sum(self.usd(v, cc, y) for (yy, c, cc), v in e['realized_bj'].items() if yy == y and c in cats)
            us = sum(self.usd(v, cc, y) for (yy, c, cc), v in e['realized'].items() if yy == y and c in cats)
            self.check(f'{y} 年度归属: 按北京时间归集 vs 按券商(美东交易日)归集的交易盈亏', us, bj, 1e9,
                       '仅提示差异，不影响通过；跨年夜成交在两种口径下归属不同', REF)
        # 原则：凡有收益都必须归入一或二，不得因 policy=不计 而漏计
        for y in self.years:
            for k in EXTRA_ITEMS:
                if '不计' in self.parts(k):
                    v = self.extra_value(y, k, '不计')[0]
                    self.check(f'{y} 收益全覆盖: “{k}”设为不计的部分不得有正收益', 0, max(v, 0), 0.005,
                               '有收益的项目须归入一(财产转让)或二(利息股息红利)；不计只用于支出类')
        self.check_cash_conservation()
        self.build_inventory()
        self.build_dividend_wht()
        self.check_income_summary()
        self.check_crs()
        # 完整性：两表 + 未列入项 = 权益法总盈亏
        for y in self.years:
            t1 = self.T1[self.T1.年份 == y].iloc[0]['合计']
            b = self.T2[self.T2.年份 == y].iloc[0]
            t2 = b['税前合计'] + b['境外已扣税(含退税冲回)'] + b['减:买债垫付应计利息']
            o = self.OTH[self.OTH.年份 == y].金额.sum()
            shift = sum(a['value'] for a in self.adj_amt if a['income_year'] == y) - sum(a['value'] for a in self.adj_amt if a['cash_year'] == y)
            total = sum(self.usd(self.eq[(y, k)]['总盈亏'], k, y) for k in ('USD', 'HKD'))
            self.check(f'{y} 完整性: 表1+表2+未列入项 = 权益法总盈亏', total, t1 + t2 + o + shift, 0.05,
                       '推算调整在发生年与抵减年之间平移' if abs(shift) > 0 else '')

    def check_cash_conservation(self):
        """与成本算法无关的守恒核对：按类别累计 已实现 + 年末浮盈 = 累计交易现金 + 年末持仓市值。"""
        CAT = {'证券': '股票/ETF', '期权': '期权', '基金': '基金', '债券': '债券'}
        extra = {'期权现金交割': '期权', '债券到期本金': '债券', '股票交易-印花税退回': '股票/ETF'}
        cash, real = defaultdict(float), defaultdict(float)
        for y in self.years:
            for r in self.s[y]['证券-交易流水'].itertuples():
                cash[(CAT[r.品类], r.币种)] += r.变动金额
            for r in self.CI[(self.CI.年度 == y) & self.CI.分类.isin(list(extra))].itertuples():
                cash[(extra[r.分类], r.币种)] += r.金额
            for (yy, c, cc), v in self.e['realized'].items():
                if yy == y: real[(c, cc)] += v
            h = self.end_holdings(y)
            mv_sym = h.groupby('代码名称')['市值'].sum().to_dict() if len(h) else {}
            mv, unr = defaultdict(float), defaultdict(float)
            for sym, (q, c, cat, ccy) in self.e['snaps'][y].items():
                if abs(q) > 1e-6:
                    mv[(cat, ccy)] += mv_sym[sym]; unr[(cat, ccy)] += mv_sym[sym] - c
            for key in sorted(set(cash) | set(real), key=str):
                if key[0] == '期货': continue
                self.check(f'{y} 累计现金守恒 {key[0]}({key[1]}): 累计已实现+年末浮盈 = 累计交易现金+年末市值',
                           cash[key] + mv[key], real[key] + unr[key], 0.05, '不依赖成本计算方法，验证没有凭空产生或丢失的盈亏')

    def build_inventory(self):
        """条目覆盖清单：每个工作表的每类记录 → 处理方式与去向；并核对行数全部覆盖。"""
        P, inv = self.pol, []
        def dest(cls):
            m = {'外部出入金': '不属收益(出入金)', '内部划转': '不属收益(自有账户间)', '股息(税前)': '二', '利息-债券票息': '二',
                 '利息-股票借出收益': '二', '股息预扣税': '二(预扣税)', '期权现金交割': '一(期权)', '股票交易-印花税退回': '一(股票)',
                 '债券到期本金': f'{P["债券差价"]}(债券差价)', '其他收入-平台奖励券': P['平台奖励券']}
            return m.get(cls, P['账户费用'] if cls in FEE_CLS else '?')
        tr_dest = {'证券': '一(股票/ETF)', '期权': '一(期权)', '期货': '一(期货)', '基金': f'{P["基金赎回盈亏"]}(基金,可按代码覆盖)', '债券': '成本(到期时计债券差价)'}
        for y in self.years:
            s = self.s[y]
            t = s['证券-交易流水']
            for (pl, d, cc), g in t.groupby(['品类', '方向', '币种']):
                inv.append(dict(年份=y, 工作表='证券-交易流水', 类型=f'{pl}/{d}', 币种=cc, 分类='成交', 去向=tr_dest[pl], 笔数=len(g), 金额=g['变动金额'].sum()))
            f = s['期货-交易明细']
            for (d, cc), g in (f.groupby(['方向', '币种']) if len(f) else []):
                inv.append(dict(年份=y, 工作表='期货-交易明细', 类型=d, 币种=cc, 分类='成交', 去向='一(期货)', 笔数=len(g), 金额=g['变动金额'].sum()))
            a = s['证券-资产进出']
            if len(a):
                a = a.assign(处理=[asset_how(pl, tp, r or '') for pl, tp, r in zip(a['品类'], a['类型'], a['备注'])])
                for (pl, d, how), g in a.groupby(['品类', '方向', '处理']):
                    inv.append(dict(年份=y, 工作表='证券-资产进出', 类型=f'{pl}/{d}', 币种='', 分类=how, 去向='持仓变动(盈亏在平仓时计入)', 笔数=len(g), 金额=0.0))
            d = self.CI[self.CI.年度 == y]
            for (cls, cc), g in d.groupby(['分类', '币种']):
                inv.append(dict(年份=y, 工作表='资金进出', 类型=cls, 币种=cc, 分类=cls, 去向=dest(cls), 笔数=len(g), 金额=g['金额'].sum()))
            n_rows = len(t) + len(f) + len(a) + len(s['证券-资金进出']) + len(s['期货-资金进出'])
            n_inv = sum(r['笔数'] for r in inv if r['年份'] == y)
            self.check(f'{y} 条目覆盖: 交易/期货/资产进出/资金进出 全部行都已归类', n_rows, n_inv, 0, '覆盖清单见“条目覆盖”页')
            unk = [r for r in inv if r['年份'] == y and ('?' in r['去向'] or str(r['分类']).startswith('?'))]
            self.check(f'{y} 条目覆盖: 没有去向不明的类别', 0, len(unk), 0, str(unk)[:200])
        self.INV = pd.DataFrame(inv).round(2)

    def build_dividend_wht(self):
        """股息与美国预扣税逐笔对照（按日期+代码匹配），用于抵免/净额口径与完税凭证核对。"""
        rows = []
        def tk(rem):
            for pat in (r'#([A-Z.]+)', r'^([A-Z.]{1,6})\s', r'-\s*([A-Z.]{1,6})\s'):
                m = re.search(pat, rem)
                if m: return m.group(1)
            return ''
        d = self.CI[self.CI.分类.isin(['股息(税前)', '股息预扣税'])].copy()
        d['代码'] = [tk(r) for r in d.备注]
        for (y, dt_, code), g in d.groupby(['年度', '日期', '代码']):
            div = g[g.分类 == '股息(税前)'].金额.sum(); w = g[g.分类 == '股息预扣税'].金额.sum()
            rows.append(dict(年份=y, 日期=dt_, 代码=code, 股息=div, 预扣税=w, 预扣比例=round(-w / div, 4) if div else None,
                             说明='' if div and abs(-w / div - 0.10) < 0.005 else ('退税/冲回' if not div else ('未预扣' if not w else '比例非10%'))))
        self.DW = pd.DataFrame(rows).round(2)
        for y in self.years:
            g = self.DW[self.DW.年份 == y]
            self.check(f'{y} 股息/预扣逐笔对照合计 = 表2', self.cash_sum(y, '股息(税前)') + self.cash_sum(y, '股息预扣税'),
                       g.股息.sum() + g.预扣税.sum(), 0.02, f'未预扣{(g.说明 == "未预扣").sum()}笔，退税/冲回{(g.说明 == "退税/冲回").sum()}笔，比例非10%{(g.说明 == "比例非10%").sum()}笔')

    def check_income_summary(self):
        for y, path in sorted(self.files['income'].items()):
            if y not in self.years: continue
            wb = self.io.read_xlsx(path, self.io.cache)
            df = wb['股息、利息及其他收入']
            ird = None
            for r in self.io.read_raw_rows(path, '参考汇率'):
                if r and isinstance(r[0], str) and re.match(r'^\s*Dec\s+\d{4}', r[0]):
                    ird = float(r[1])
            converted = set(df['币种']) == {'HKD'} and len(self.ci(y, '股息(税前)')) > 0
            quirk = self.CI[(self.CI.年度 == y) & self.CI.备注.str.startswith('Return Withholding Tax')].金额.sum()
            def ours(cls, ccy):
                d = self.ci(y, cls); return d[d.币种 == ccy].金额.sum()
            specs = [('全年股息', ['股息(税前)'], quirk, HARD), ('全年利息', ['利息-股票借出收益'], None, HARD),
                     ('全年其他收入', ['其他收入-平台奖励券'], None, REF)]
            for col, cls, alt, lvl in specs:
                if converted:
                    exp = pd.to_numeric(df[col]).sum()
                    act = sum(ours(c, 'USD') for c in cls) * ird + sum(ours(c, 'HKD') for c in cls)
                    alt_v = (alt or 0) * ird
                    tag, tol = f'(HKD,按IRD {ird}折算)', 0.05 * ird + 0.02
                else:
                    for ccy in ('USD', 'HKD'):
                        exp = pd.to_numeric(df[df.币种 == ccy][col]).sum()
                        act = sum(ours(c, ccy) for c in cls)
                        alt_v = alt if (alt and ccy == 'USD') else 0
                        ok_alt = abs(act + alt_v - exp) <= 0.02 and alt_v
                        self.check(f'{y} {col} vs 富途收入汇总({ccy})', exp, act + alt_v if ok_alt else act, 0.02,
                                   '富途把“Return Withholding Tax”退税计入了股息' if ok_alt else '', lvl)
                    continue
                ok_alt = abs(act + alt_v - exp) <= tol and alt_v
                self.check(f'{y} {col} vs 富途收入汇总{tag}', exp, act + alt_v if ok_alt else act, tol,
                           '富途把“Return Withholding Tax”退税计入了股息' if ok_alt else '', lvl)

    def check_crs(self):
        pat = re.compile(r'账户-?\S*\s+HKD\s*([\d.]+)\s+HKD\s*([\d.]+)\s+HKD\s*([\d.]+)\s+HKD\s*([\d.]+)\s+HKD\s*([\d.]+)')
        for y, path in sorted(self.files['crs'].items()):
            if y not in self.years: continue
            txt = PdfReader(path).pages[0].extract_text()
            rows = [list(map(float, m)) for m in pat.findall(txt)]
            if not rows:
                self.check(f'{y} CRS 申报解析', 1, 0, 0, '未能解析 PDF 中的账户数据', REF); continue
            bal, div, intr, gross = (sum(r[i] for r in rows) for i in range(4))
            eq_usd = sum(self.usd(self.eq[(y, k)]['期末权益'], k, y) for k in ('USD', 'HKD'))
            r = bal / eq_usd if eq_usd else 0
            self.check(f'{y} CRS 账户价值隐含 USD/HKD 应落在联系汇率区间', 7.80, r, 0.05, f'CRS 账户价值 HKD {bal:,.2f} ÷ 计算期末权益 USD {eq_usd:,.2f}', REF)
            self.check(f'{y} CRS 股息(HKD) vs 计算股息×隐含汇率', div, self.cash_sum(y, '股息(税前)') * r, max(2, div * 0.002), '', REF)
            self.check(f'{y} CRS 利息(HKD) vs (票息+借券利息)×隐含汇率', intr,
                       (self.cash_sum(y, '利息-债券票息') + self.cash_sum(y, '利息-股票借出收益')) * r, max(5, intr * 0.002), '', REF)
            sells = sum(self.usd(v[2], k[2], y) for k, v in self.e['turn'].items() if k[0] == y and k[1] != '期货')
            self.check(f'{y} CRS 总卖出(HKD) vs (股票/期权/基金卖出赎回额+债券到期本金)×隐含汇率', gross,
                       (sells + self.cash_sum(y, '债券到期本金')) * r, gross * 0.005, '容差0.5%', REF)

    # ---------- 输出 ----------
    def fx_statement(self):
        out = []
        for y in self.years:
            f = self.fx[str(y)]
            hk = self.hk_notes(y)
            line = (f'{y}年：美元按原币计；' + (f'港币收支（{"，".join(hk)}）' if hk else '无港币收支，') +
                    f'按 {f["date"]} 中国外汇交易中心受权公布的人民币汇率中间价 1USD={f["USD_CNY"]}CNY、1HKD={f["HKD_CNY"]}CNY '
                    f'交叉折算为 1USD={self.rate(y):.4f}HKD。申报时美元折人民币亦用 1USD={f["USD_CNY"]}CNY。来源：{f["source"]}')
            out.append(line)
        return out

    def fingerprint(self):
        blob = pd.concat([self.T1.astype(str), self.T2.astype(str), self.TAX.astype(str), self.CK.astype(str), self.OTH.astype(str)]).to_csv()
        return hashlib.md5(blob.encode()).hexdigest()

    def run(self):
        self.reconcile()
        self.build_tables()
        self.build_tax()
        self.cross_checks()
        self.CK = pd.DataFrame(self.checks)
        return self
