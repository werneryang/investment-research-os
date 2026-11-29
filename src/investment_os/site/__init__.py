"""研究门户（静态网站）：把登记、数据目录、运行记录与报告发布为可浏览的研究成果（模块 O）。

网站只读取已有的结构化记录，不重新计算研究结果。各页面的分工：

- 系统研究什么、从哪里进入：首页列出研究对象及其子类；对象页（browse/<object>/）按子类与研究问题
  列出研究；全部研究页（research.html）提供对象 × 问题的组合筛选。三者读取同一份登记的对应关系
- 研究发现了什么：研究页（studies/<id>/）的关键发现与图表
- 这些发现有多可靠：研究页的证据面板与数据覆盖、数据与方法页
- 系统能研究什么：研究能力地图（map.html）；系统状态放在页脚与 methods.html#status
- 可以用哪些免费资源：数据资源目录（sources.html），由 config/sources.yaml 生成

输出：

    index.html                      首页：研究对象与子类
    browse/<object>/index.html      对象页：按子类与研究问题列出研究
    research.html                   全部研究与组合筛选
    studies/<study_id>/index.html   研究页（最新运行；地址不变）
    runs/<run_id>/                  每次运行：完整报告、图表、chart.json（交互图表数据）、manifest.json、result.json
    latest/<study_id>/report.html   最新完整报告的稳定地址
    history/<study_id>.html         旧地址，转到研究页的历史部分
    map.html、methods.html           研究能力地图；数据、方法与状态
    lineage.html                    研究依赖图（只有中文）：研究 → 计算 → 数据集 → 来源，未使用的模块与断链
    sources.html                    数据资源目录（已接入与候选来源）
    en/…                            上述页面的英文版（index、map、sources、methods、studies/<id>/）；与中文共用 assets/、runs/
    summary.json                    页面所示内容的机器可读摘要

页面顶端可切换中英文（见 i18n.py）；完整报告 report.html 只有中文。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from ..archive import archived_runs
from ..data.store import DataStore
from ..lineage import build as build_lineage
from ..maintenance import check_calendar
from ..registry import Registry
from .capability import capability_page, summary
from .collect import collect_runs, datasets, fundamentals_datasets, ordered_studies
from .common import e, repo_url
from .notes import note_catalog, write_pages
from ..notes import load_notes
from . import browse, discovery
from .references import reference_page_part, company_reference_part
from .entities import build_index
from .i18n import LANGS, load_phrases, use
from .lineage import lineage_page
from .methods import methods_page
from .renderers import get_renderer
from .sources import catalog, sources_page
from .study import redirect, study_page

__all__ = ["build_site"]

_OUTPUT_MARKER = ".iros-site.json"
_PROTECTED_DIRS = ("src", "config", "data", "runs", "reports", "notes", "site", "tests", "scripts", "docs",
                   ".git", ".claude", ".venv")


def _check_output(root: Path, out: Path, archive: Path | None) -> None:
    """只允许新目录、空目录或本工具登记过且没有额外文件的输出目录。"""
    if out.is_symlink():
        raise ValueError(f"网站输出不能是符号链接：{out}")
    target, root = out.resolve(), root.resolve()
    protected = [(root / name).resolve() for name in _PROTECTED_DIRS]
    if archive is not None:
        protected.append(archive.resolve())
    if root.is_relative_to(target) or any(
            target.is_relative_to(p) or p.is_relative_to(target) for p in protected):
        raise ValueError(f"网站输出与项目源文件、数据或档案目录重叠：{out}")
    if not out.exists():
        return
    if not out.is_dir():
        raise ValueError(f"网站输出不是目录：{out}")
    if not any(out.iterdir()):
        return
    marker = out / _OUTPUT_MARKER
    try:
        recorded = json.loads(marker.read_text(encoding="utf-8"))
        if (not isinstance(recorded, dict) or recorded.get("kind") != "iros-site.v1"
                or not isinstance(recorded.get("paths"), list)
                or not all(isinstance(p, str) for p in recorded["paths"])):
            raise ValueError("无效的输出目录标记")
    except (OSError, ValueError) as exc:
        raise ValueError(f"拒绝清空未标记的网站目录：{out}；请选择新目录或先移走旧目录") from exc
    paths = list(out.rglob("*"))
    if any(p.is_symlink() for p in paths):
        raise ValueError(f"网站输出中含符号链接，拒绝清空：{out}")
    extra = {p.relative_to(out).as_posix() for p in paths} - set(recorded["paths"]) - {_OUTPUT_MARKER}
    if extra:
        raise ValueError(f"网站输出中含未登记文件或目录，拒绝清空：{', '.join(sorted(extra))}")


def _copy_run(root: Path, item: dict[str, Any], dest: Path, phrases: dict[str, str]) -> list[str]:
    """复制报告、图表与原始记录。报告顶部加返回导航。返回复制的图表文件名。

    交互图表数据按语言各写一份（chart.json 中文，chart.en.json 英文），图上的文字跟随页面语言。"""
    dest.mkdir(parents=True, exist_ok=True)
    manifest = item["manifest"]
    figures = []
    for out in manifest.get("outputs", []):
        src = root / out["path"]
        if src.name == "report.html":
            text = src.read_text(encoding="utf-8").replace(
                "<main><h1>",
                f'<main><p style="margin:0 0 1rem"><a href="../../studies/{e(manifest["study_id"])}/">'
                '← 返回研究详情</a></p><h1>', 1)
            (dest / "report.html").write_text(text, encoding="utf-8")
        elif src.suffix == ".png":
            (dest / "figures").mkdir(exist_ok=True)
            shutil.copy2(src, dest / "figures" / src.name)
            figures.append(src.name)
    run_dir = root / "runs" / manifest["run_id"]
    for name in ("manifest.json", "result.json"):
        shutil.copy2(run_dir / name, dest / name)
    renderer = get_renderer(item["result"]["branch"])
    for language in LANGS:
        with use(language, phrases):
            chart = renderer.chart_data(item["result"])
        if chart is not None:
            name = "chart.json" if language == "zh" else f"chart.{language}.json"
            (dest / name).write_text(json.dumps(chart, ensure_ascii=False), encoding="utf-8")
    return figures


def _calendar_checks(root: Path, registry: Registry) -> dict[str, Any]:
    """每个日历的核验状态（只读，不写入登记）；本次构建没有数据时如实说明。"""
    out: dict[str, Any] = {}
    for cal_id in registry.calendars:
        try:
            out[cal_id] = check_calendar(root, cal_id)
        except (ValueError, LookupError) as exc:
            out[cal_id] = {"status": "unavailable", "message": str(exc)}
    return out


def _asset_version(assets: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in assets.rglob("*") if p.is_file()):
        digest.update(path.relative_to(assets).as_posix().encode("utf-8") + b"\0" + path.read_bytes())
    return digest.hexdigest()[:10]


def build_site(root: Path, out: Path, archive: Path | None = None) -> Path:
    """生成网站。给出 archive 时，研究历史只列已归档运行（地址长期有效）与本次最新运行。"""
    root, out = Path(root), Path(out)
    _check_output(root, out, archive)
    out.parent.mkdir(parents=True, exist_ok=True)
    # 先在同一文件系统完成生成与完整性检查；失败时保留上一版网站。
    with tempfile.TemporaryDirectory(prefix=".iros-site-", dir=out.parent) as temp:
        staged = Path(temp) / "site"
        _build_site(root, staged, archive)
        paths = sorted(p.relative_to(staged).as_posix() for p in staged.rglob("*"))
        (staged / _OUTPUT_MARKER).write_text(
            json.dumps({"kind": "iros-site.v1", "paths": paths}, ensure_ascii=False), encoding="utf-8")
        _check_output(root, out, archive)
        backup = Path(temp) / "previous"
        if out.exists():
            out.rename(backup)
        try:
            staged.rename(out)
        except OSError:
            if backup.exists():
                backup.rename(out)
            raise
    return out / "index.html"


def _build_site(root: Path, out: Path, archive: Path | None) -> Path:
    content = yaml.safe_load((root / "site" / "content.yaml").read_text(encoding="utf-8")) or {}
    registry, store = Registry.load(root), DataStore(root)
    out.mkdir(parents=True)
    shutil.copytree(root / "site" / "assets", out / "assets")
    shutil.copytree(root / "site" / "method-atlas", out / "method-atlas")
    archived = archived_runs(archive) if archive is not None else None

    discovery.validate(content)
    definitions = {p.stem: yaml.safe_load(p.read_text()) for p in (root / "config" / "studies").glob("*.yaml")}
    by_study = collect_runs(root)
    studies = ordered_studies(by_study, content)
    latest: dict[str, dict[str, Any]] = {}
    shown: dict[str, list[dict[str, Any]]] = {}
    phrases, untranslated = load_phrases(root), set()
    for study_id in studies:
        runs = by_study[study_id]
        if archived is not None:
            runs = [r for i, r in enumerate(runs) if i == 0 or r["manifest"]["run_id"] in archived]
        for item in runs:
            item["figures"] = _copy_run(root, item, out / "runs" / item["manifest"]["run_id"], phrases)
        latest[study_id], shown[study_id] = runs[0], runs

    ds_rows = datasets(registry, store) + fundamentals_datasets(registry, root)
    ds_by_id = {d["dataset_id"]: d for d in ds_rows}
    commit = next(iter(latest.values()))["manifest"]["code"].get("git_commit") if latest else None
    build = {
        "built_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "commit": os.environ.get("GITHUB_SHA") or commit,
        "repo_url": repo_url(root),
        "tagline": content.get("tagline", ""),
        "asset_version": _asset_version(out / "assets"),
    }

    for study_id in studies:
        run_id = latest[study_id]["manifest"]["run_id"]
        (out / "latest" / study_id).mkdir(parents=True)
        shutil.copy2(out / "runs" / run_id / "report.html", out / "latest" / study_id / "report.html")
        (out / "history").mkdir(exist_ok=True)
        (out / "history" / f"{study_id}.html").write_text(
            redirect(f"../studies/{study_id}/#history"), encoding="utf-8")

    company_references = build_index(root, content, definitions)
    discovery_model = discovery.catalog(content, latest, definitions, ds_by_id, any(company_references[k] for k in ('activities', 'mappings', 'relations')), company_references)
    notes, rejected_notes = load_notes(root)
    unknown_notes = [n for n in notes if str(n["cik"]) not in company_references["by_cik"]]
    rejected_notes += [{"path": n["path"], "issues": ["unregistered_subject"]} for n in unknown_notes]
    notes = [n for n in notes if n not in unknown_notes]
    discovery_model["notes"] = note_catalog(notes, company_references)
    calendar_checks = _calendar_checks(root, registry)
    cap = summary(content, registry, ds_by_id, latest)
    # 中文页面在根目录，英文页面在 en/；英文页面上没有译文的原文记入 untranslated
    write_pages(out, notes, build, root)
    for language in LANGS:
        base = out if language == "zh" else out / language
        base.mkdir(exist_ok=True)
        with use(language, phrases, untranslated if language == "en" else None):
            for study_id in studies:
                page_dir = base / "studies" / study_id
                page_dir.mkdir(parents=True)
                (page_dir / "index.html").write_text(
                    study_page(study_id, shown[study_id], archived, registry, content, build, company_reference_part(latest[study_id]["result"], company_references, discovery_model["studies"], discovery_model["notes"])), encoding="utf-8")
            frequency = {k: d["frequency"] for k, d in ds_by_id.items()}
            (base / "index.html").write_text(browse.home_page(content, discovery_model, latest, build), encoding="utf-8")
            (base / "research.html").write_text(discovery.page(content, discovery_model, latest, build, frequency), encoding="utf-8")
            for obj in content["classification"]["objects"]:
                (base / "browse" / obj).mkdir(parents=True)
                (base / "browse" / obj / "index.html").write_text(
                    browse.object_page(content, discovery_model, latest, build, obj, frequency), encoding="utf-8")
            (base / "map.html").write_text(capability_page(content, registry, ds_by_id, latest, build, discovery_model), encoding="utf-8")
            (base / "sources.html").write_text(sources_page(content, registry, ds_by_id, build, reference_page_part(root, company_references, discovery_model["studies"])), encoding="utf-8")
            (base / "methods.html").write_text(
                methods_page(content, registry, ds_rows, latest, build, calendar_checks), encoding="utf-8")
            discovery.verify_targets(base, out, [*discovery_model["studies"], *discovery_model["references"], *discovery_model["notes"]])
    graph = build_lineage(root)
    (out / "lineage.html").write_text(lineage_page(graph, build, set(latest)), encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")

    doc = {
        "build": build,
        "capability": cap,
        "classification": discovery_model,
        "subject_index": company_references,
        "notes_rejected": rejected_notes,
        # 英文页面上仍显示中文原文的文字（需要在 site/en.yaml 补译文）
        "untranslated": sorted(untranslated),
        "calendar_checks": calendar_checks,
        "lineage": {"counts": graph["counts"], "unused": graph["unused"], "broken": graph["broken"]},
        "datasets": ds_rows,
        "sources": catalog(registry, ds_by_id),
        "runs": [{
            "run_id": i["manifest"]["run_id"], "study_id": s,
            "status": i["manifest"]["status"], "result_hash": i["manifest"].get("result_hash"),
            "code": i["manifest"]["code"], "inputs": i["manifest"].get("inputs", []),
            "data_cutoff": i["result"]["data_cutoff"], "findings": i["findings"],
            "coverage": {k: i["result"]["coverage"].get(k)
                         for k in ("expected_days", "due_days", "curve_days", "missing_days", "pending_days",
                                   "coverage_acceptable", "period_complete", "completeness",
                                   "calendar_unverified")},
            "unsupported": i["result"].get("unsupported", []),
            "validation": {k: v.get("status") for k, v in i["result"]["validation"].items()},
            "reproduced": i["verification"]["reproduced"] if i["verification"] else None,
            "artifact_integrity": i["artifact_integrity"],
            "history": len(shown[s]),
        } for s, i in latest.items()],
    }
    (out / "summary.json").write_text(json.dumps(doc, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return out / "index.html"
