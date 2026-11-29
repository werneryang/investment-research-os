"""Two-level browsing: the home page lists objects and their subtypes; each object page lists studies by
subtype and question. Both read the same paired routes as the full filter page (research.html)."""
from __future__ import annotations

from typing import Any

from .catalog import study_view
from .notes import company_directory
from .common import e, shell
from .discovery import label
from .i18n import L, is_en, te, tx
from .renderers import get_renderer
from .visuals import heatmap


def _members(content):
    return {sid for c in content.get('collections', {}).values() for sid in c['members']}


def _primary(rec):
    return next((r for r in rec['routes'] if r.get('primary')), None)


def _end(cutoff: str) -> str:
    return cutoff + '-12-31' if len(cutoff) == 4 else cutoff + '-31' if len(cutoff) == 7 else cutoff


def _shelves(content, model):
    """每个对象子类：主归属在此的研究（direct），以及只有次要入口在此的研究（related）。"""
    members = _members(content)
    direct: dict[tuple[str, str], list[dict]] = {}
    related: dict[tuple[str, str], set[str]] = {}
    for rec in model['studies']:
        if rec['id'] in members:
            continue
        main = _primary(rec)
        if main:
            direct.setdefault((main['object'], main['subject']), []).append(rec)
        for r in rec['routes']:
            if r['available'] and not (main and (r['object'], r['subject']) == (main['object'], main['subject'])):
                related.setdefault((r['object'], r['subject']), set()).add(rec['id'])
    return direct, related


def _company_name(rec):
    title = tx(rec['title'])
    for sep in ('：', ': '):
        if sep in title:
            return title.split(sep, 1)[0]
    return title


def coverage_matrix(tax, published):
    """研究对象 × 研究问题的已发布研究数：一眼看出哪里有研究、哪里还空着；单元格链接到全部研究页的组合筛选。"""
    count = {}
    for rec in published:
        for pair in {(r['object'], r['question']) for r in rec['routes'] if r['available'] and r.get('object')}:
            count[pair] = count.get(pair, 0) + 1
    if not count:
        return ''
    objects = [(o, label(v['name'])) for o, v in tax['objects'].items()]
    questions = [(q, label(v['name'])) for q, v in tax['questions'].items() if any(k[1] == q for k in count)]
    table = heatmap(objects, questions, lambda o, q: (count[(o, q)], None) if (o, q) in count else None, lambda v: str(int(v)),
                    diverging=False, row_head=L('对象 \\ 问题', 'Object \\ question'),
                    legend=L('已发布研究数；— 表示尚无研究', 'published studies; — means none yet'),
                    link=lambda o, q: f'research.html?object={o}&question={q}')
    return (f'<details class="home-matrix"><summary>{L("研究覆盖：对象 × 问题", "Coverage: object × question")}</summary>'
            f'{table}</details>')


def home_page(content, model, latest, build):
    tax = content['classification']
    members = _members(content)
    direct, _ = _shelves(content, model)
    published = [r for r in model['studies'] if r['published'] and r['id'] not in members]
    companies = [r for r in model['studies'] if r['published'] and r['id'] in members]
    cutoffs = [str(i['result']['data_cutoff']) for i in latest.values() if i['result'].get('data_cutoff')]
    newest = max(cutoffs, key=_end) if cutoffs else '—'
    counts = L(f'{len(published)} 项研究', f'{len(published)} studies')
    if companies:
        counts += L(f' + {len(companies)} 家公司财报', f' + {len(companies)} company filings')
    meta = L(f'{counts} · 最新数据截至 {e(newest)} · 个人研究记录，不构成投资建议',
             f'{counts} · latest data {e(newest)} · personal research record, not investment advice')

    cards, empty = [], []
    for obj, v in tax['objects'].items():
        name = e(label(v['name']))
        link = f'<a class="pill" href="browse/{e(obj)}/">{name}</a>'
        if any(r['published'] for subject in v['children'] for r in direct.get((obj, subject), [])):
            cards.append(link)
        else:
            empty.append(link)
    none = (f'<details><summary>{L("其他研究对象", "Other research objects")}</summary>'
            f'<p class="question-pills">{" ".join(empty)}</p></details>') if empty else ''
    loose = sum(not _primary(r) for r in published)
    if loose:
        none += (f'<p class="small"><a href="research.html#object-unclassified">'
                 f'{L(f"{loose} 项研究尚未分类", f"{loose} unclassified studies")}</a></p>')
    search = (f'<form class="home-search" action="research.html" method="get" role="search">'
              f'<input id="home-query" type="search" name="search" aria-label="{L("搜索研究", "Search research")}" '
              f'placeholder="{L("按公司或问题查研究，例如 NVIDIA、收益率曲线", "Search research by company or question, e.g. NVIDIA, yield curve")}">'
              f'<button type="submit">{L("搜索", "Search")}</button><a href="research.html">{L("高级筛选", "Advanced filters")}</a></form>')
    atlas = "../method-atlas/" if is_en() else "method-atlas/"
    replay = atlas + "results/20261126-execute-market-drawdown-replays.html"
    directory = L("https://werneryang.github.io/", "https://werneryang.github.io/en/")
    body = (f'<header class="hero"><div class="wrap">'
            f'<p class="small"><a href="{directory}">{L("← 返回项目导航", "← Back to project directory")}</a></p>'
            '<h1>Investment Research OS</h1>'
            f'<p class="tagline">{L("用公开数据研究市场、行业与公司。", "Market, industry and company research using public data.")}</p>'
            f'<p class="small muted">{meta}</p></div></header><main class="wrap home">'
            f'<div class="home-actions"><a href="research.html"><strong>{L("看研究成果", "Explore research")}</strong>'
            f'<span>{L("公司报告、市场研究与历史分析", "Company reports, market studies and historical analysis")}</span></a>'
            f'<a href="{atlas}"><strong>{L("找研究方法", "Find a research method")}</strong>'
            f'<span>{L("按投资逻辑或研究环节查方法卡", "Browse method cards by investment logic or research stage (Chinese)")}</span></a></div>'
            f'<label for="home-query">{L("搜索研究目录（公司、报告与研究问题）", "Search the research directory by company, report or question")}</label>{search}'
            f'<section class="home-case"><h2>{L("跟着案例做研究", "Follow a research case")}</h2>'
            f'<p>{L("市场下跌时，怎样判断压力到了哪一层？", "During a market drawdown, how far has financial stress spread?")}</p>'
            f'<ol><li><a href="{atlas}#method=market-drawdown-layer-diagnosis">{L("查看判断方法", "Examine the method")}</a></li>'
            f'<li><a href="{replay}#findings">{L("对照四次历史回放", "Compare four historical episodes")}</a></li>'
            f'<li><a href="{replay}#limitations">{L("查看信号局限与待解问题", "Inspect limitations and open questions")}</a></li></ol></section>'
            f'<section><h2>{L("按研究对象浏览", "Browse by research object")}</h2>'
            f'<p class="question-pills">{" ".join(cards)}</p>{none}{coverage_matrix(tax, published)}</section>'
            f'<nav class="home-tools" aria-label="{L("辅助导航", "Supporting resources")}"><a href="map.html">{L("研究能力地图", "Capability map")}</a>'
            f'<a href="sources.html">{L("数据资源目录", "Data sources")}</a>'
            f'<a href="methods.html">{L("数据、方法与状态", "Data, methods and status")}</a></nav></main>')
    return shell('Investment Research OS', body, build, page='index.html', active='index.html')


def _badge(view):
    if view is None:
        return ''
    if view.failed:
        cls, text = 'bad', L('检查未通过', 'Failed checks')
    elif view.limited:
        cls, text = 'warn', L('有限制', 'Limited')
    else:
        return ''
    tip = L('；', '; ').join(n.text for n in view.notices if n.level in ('fail', 'warn'))
    return f' <span class="limit-badge {cls}" title="{e(tip)}">{text}</span>'


def _href(route, up):
    return up + ('../' if is_en() and route['report'] else '') + route['href']


def object_page(content, model, latest, build, obj, frequency=None):
    tax = content['classification']
    v = tax['objects'][obj]
    up = '../../'
    members = _members(content)
    direct, related = _shelves(content, model)
    by_id = {r['id']: r for r in model['studies']}
    qnames = {q: label(x['name']) for q, x in tax['questions'].items()}
    views = {sid: study_view(sid, latest[sid], content['studies'].get(sid, {}), frequency) for sid in latest}

    def row(rec, extra=''):
        view = views.get(rec['id'])
        if not view:
            return f'<li class="shelf-row muted">{te(rec["title"])} · {L("尚未发布", "Not published")}</li>'
        return (f'<li class="shelf-row"><div><a href="{up}studies/{e(rec["id"])}/">{view.title}</a>{_badge(view)}'
                f'<p>{view.finding}</p>{extra}</div><span class="small muted nowrap">{L("截至", "Data to")} {e(view.cutoff)}</span></li>')

    def collection(lead):
        out = []
        for c in content.get('collections', {}).values():
            if c['lead'] != lead:
                continue
            heads = [L('公司', 'Company'), L('财年末', 'Fiscal year end'), L('营收（十亿美元）', 'Revenue (USD bn)'), L('同口径同比', 'Comparable YoY')]
            trs = []
            for sid in c['members']:
                item = latest.get(sid)
                if not item:
                    continue
                renderer = get_renderer(item['result']['branch'])
                cells = renderer.summary_row(item['result']) if renderer.summary_row else ['—'] * 3
                trs.append(f'<tr><td><a href="{up}studies/{e(sid)}/">{e(_company_name(by_id[sid]))}</a>{_badge(views[sid])}</td>'
                           + ''.join(f'<td>{x}</td>' for x in cells) + '</tr>')
            if trs:
                out.append(f'<div class="scroll"><table><thead><tr>{"".join(f"<th>{h}</th>" for h in heads)}</tr></thead><tbody>{"".join(trs)}</tbody></table></div>')
        return ''.join(out)

    sections, quiet, shown, total, companies = [], [], [], 0, 0
    leads = {c['lead']: c for c in content.get('collections', {}).values()}
    order = sorted(v['children'], key=lambda s: not direct.get((obj, s)))
    for s in order:
        own = direct.get((obj, s), [])
        shelf: dict[str, list[str]] = {}
        main_q = {}
        for rec in own:
            q = _primary(rec)['question']
            main_q[rec['id']] = q
            shelf.setdefault(q, []).append(row(rec, collection(rec['id'])))
        also: dict[tuple[str, str], list[str]] = {}
        for sid in [r['id'] for r in model['studies']]:
            rec = by_id[sid]
            if sid in members:
                continue
            for r in rec['routes']:
                if r['object'] != obj or r['subject'] != s or not r['available'] or main_q.get(sid) == r['question']:
                    continue
                topic = label(tax['questions'][r['question']]['children'][r['topic']])
                links = also.setdefault((r['question'], sid), [])
                link = f'<a href="{e(_href(r, up))}">{e(topic)}</a>'
                if link not in links:
                    links.append(link)
        for (q, sid), links in also.items():
            shelf.setdefault(q, []).append(f'<li class="shelf-row see-also"><div><span class="muted">{L("另见", "See also")}</span> '
                                           f'{te(by_id[sid]["title"])} › {L("、", ", ").join(links)}</div></li>')
        if not shelf:
            quiet.append(e(label(v['children'][s])))
            continue
        shown.append(s)
        published = sum(r['published'] and r['id'] not in leads for r in own)
        firms = sum(sid in latest for r in own if r['id'] in leads for sid in leads[r['id']]['members'])
        total, companies = total + published, companies + firms
        count = L(' · ', ' · ').join(x for x in (L(f'{published} 项', f'{published}') if published else '',
                                                 L(f'{firms} 家公司', f'{firms} companies') if firms else '') if x) \
            or (L('暂无专门研究', 'No dedicated study') if not own else L('尚未发布', 'Not published'))
        # 本子类研究的主问题在前，只有「另见」入口的问题在后
        ordered = sorted((q for q in tax['questions'] if q in shelf), key=lambda q: q not in main_q.values())
        groups = ''.join(f'<h3>{e(qnames[q])}</h3><ul class="shelf-rows">{"".join(shelf[q])}</ul>' for q in ordered)
        sections.append(f'<section class="subject" id="{e(s)}"><h2>{e(label(v["children"][s]))} <span class="muted">{count}</span></h2>{groups}</section>')

    refs = [m for m in model['references'] if any(r['object'] == obj for r in m['routes'])]
    if refs:
        items = ''.join(f'<li><a href="{up}{e(next(r for r in m["routes"] if r["object"] == obj)["href"])}">{e(label(m["title"]))}</a>'
                        f' · {m["record_count"]} {L("条登记记录", "registered records")}</li>' for m in refs)
        sections.append(f'<section class="subject" id="references"><h2>{L("参照资料", "Reference materials")} <span class="muted">{L("不计入研究", "not counted as studies")}</span></h2><ul>{items}</ul></section>')
    states = {'planned': L('规划中', 'Planned'), 'data': L('已有数据，尚无研究', 'Data available; no study'),
              'registered': L('数据已登记，本次构建未取得', 'Data registered; unavailable in this build')}
    caps = [c for c in model['capabilities'] if c['routes'][0]['object'] == obj]
    if caps:
        items = ''.join(f'<li>{e(label(v["children"][c["routes"][0]["subject"]]))} · {e(qnames[c["routes"][0]["question"]])} · '
                        f'{states[c["state"]]}<span class="small muted"> · {e(label(c["routes"][0]["scope"]))}</span></li>' for c in caps)
        sections.append(f'<section class="subject" id="data-plans"><h2>{L("数据与规划", "Data and plans")}</h2><ul>{items}</ul></section>')

    jump = ''.join(f'<a class="pill" href="#{e(s)}">{e(label(v["children"][s]))}</a>' for s in shown)
    notes_part = company_directory(model.get('notes', [])) if obj == 'company' else ''
    quiet_line = f'<p class="small muted">{L("暂无内容：", "Nothing yet: ")}{L("、", ", ").join(quiet)}</p>' if quiet else ''
    others = ' · '.join(f'<a href="../{e(k)}/">{e(label(x["name"]))}</a>' for k, x in tax['objects'].items() if k != obj)
    name = label(v['name'])
    found = L('、', ', ').join(x for x in (L(f'{total} 项研究', f'{total} studies') if total else '',
                                           L(f'{companies} 家公司', f'{companies} companies') if companies else '') if x)
    intro = L(f'{found}，按子类与研究问题列出。', f'{found}, listed by subtype and research question.') if found else \
        L('尚无以此为主归属的研究；下方列出相关入口、数据与规划。', 'No studies have this as their primary object; related entries, data and plans are listed below.')
    body = (f'<header class="hero"><div class="wrap"><nav class="crumbs small"><a href="{up}index.html">{L("首页", "Home")}</a> › {e(name)}</nav>'
            f'<h1>{e(name)}</h1><p class="tagline">{intro}</p></div></header><main class="wrap object-page">'
            f'<p class="question-pills">{jump}<a href="{up}research.html?object={e(obj)}">{L("按问题、期间与频率筛选", "Filter by question, period and frequency")} ›</a></p>'
            f'{quiet_line}{"".join(sections)}{notes_part}<p class="small home-more">{L("其他对象：", "Other objects: ")}{others}</p></main>')
    return shell(f'{name} · Investment Research OS', body, build, page=f'browse/{obj}/', active='index.html')
