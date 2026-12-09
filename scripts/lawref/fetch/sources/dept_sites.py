"""国务院部门官网直采。

国家规章库比部门官网滞后约 1–2 个月，这里按 `fetch/dept_sites.json` 配置，
直接从各部门官网的“政策法规/规章”列表页抽取条目，复用 pipeline 的下载、
解析、去重和写文件流程。

每个部门可以配置：
- ``home``：官网首页；``list_urls``：规章列表页（留空时从首页自动发现栏目）。
- ``item_selector/title_selector/date_selector/link_selector``：列表项的 CSS 选择器；
  都留空时用通用启发式（``<a>`` 标题 + 所在行的日期）。
- ``page_template`` / ``page_param`` / ``page_start``：翻页方式。
- ``title_include`` / ``title_exclude``：标题正则，用于只保留规章类条目。

``--probe`` 只抓列表页、报告候选数和样例，不下载正文，用于逐站校准选择器。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from lawref.dates import to_cn
from lawref.fetch import net
from lawref.fetch.cache import CacheType, DownloadCache
from lawref.fetch.models import LawItem
from lawref.fetch.sources.base import Provider
from lawref.paths import PACKAGE_DIR

# pipeline 顶层会 import sources 包，这里不能在模块加载时反向导入，
# 用到的函数（known_laws/is_known/run/Result）在函数内延迟导入。

if TYPE_CHECKING:
    from lawref.fetch.pipeline import Result

CONFIG_PATH = PACKAGE_DIR / "fetch" / "dept_sites.json"

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# 列表里常见的日期写法：2024-01-01、2024/1/1、2024.01.01、2024年1月1日
_DATE_RE = re.compile(r"(?:19|20)\d{2}\s*[-/\.年]\s*\d{1,2}\s*[-/\.月]\s*\d{1,2}\s*日?")
_TITLE_DATE_RE = re.compile(r"\s*[（(]?\s*(?:19|20)\d{2}\s*[-/\.年]\s*\d{1,2}\s*[-/\.月]\s*\d{1,2}\s*日?\s*[）)]?\s*$")
# 首页自动发现栏目时，锚文本命中的关键词
_COLUMN_RE = re.compile(r"政策法规|法律法规|法规规章|规章库|规章|法规文件|政策文件|规范性文件|法规")
# 栏目链接路径里的提示词，用于给候选排序
_PATH_HINT_RE = re.compile(r"fgs|zcfg|fgwj|fg|law|regul|policy|zhengce|flfg", re.I)


def load_config(path: Path | str | None = None) -> dict:
    data = json.loads(Path(path or CONFIG_PATH).read_text(encoding="utf-8"))
    defaults = data.get("defaults", {})
    departments = []
    for dept in data.get("departments", []):
        merged = {**defaults, **dept}
        merged["list_urls"] = list(dept.get("list_urls") or [])
        departments.append(merged)
    return {"defaults": defaults, "departments": departments}


def normalize_date(text: str | None) -> str | None:
    """从一段文本里抽出第一个合法日期，返回 YYYY-MM-DD。"""
    if not text:
        return None
    m = _DATE_RE.search(text)
    if not m:
        return None
    nums = re.findall(r"\d+", m.group())
    if len(nums) != 3:
        return None
    y, mo, d = (int(x) for x in nums)
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def clean_title(text: str) -> str:
    title = re.sub(r"\s+", " ", text or "").strip()
    title = _TITLE_DATE_RE.sub("", title).strip()
    return title


def _abs_url(base: str, href: str) -> str:
    return urljoin(base, href)


def _row_text(anchor) -> str:
    row = anchor.find_parent(["li", "tr", "dd", "dt", "div", "p", "td"])
    return row.get_text(" ", strip=True) if row else ""


def extract_items(html: str, base_url: str, dept: dict) -> list[LawItem]:
    """从列表页 HTML 抽取规章条目。选择器缺失时走通用启发式。"""
    soup = BeautifulSoup(html, "html.parser")
    folder = f"部门规章/{dept['folder']}"
    include = re.compile(dept.get("title_include") or r".")
    exclude = re.compile(dept.get("title_exclude") or r"(?!)")
    item_sel = dept.get("item_selector")
    title_sel = dept.get("title_selector")
    date_sel = dept.get("date_selector")
    link_sel = dept.get("link_selector")

    items: list[LawItem] = []
    seen: set[str] = set()

    def add(title: str, href: str, date_text: str) -> None:
        title = clean_title(title)
        if len(title) < 6 or not include.search(title) or exclude.search(title):
            return
        url = _abs_url(base_url, href)
        if url.startswith(("javascript:", "mailto:", "#")) or url in seen:
            return
        seen.add(url)
        pub = normalize_date(date_text)
        items.append(LawItem(
            id=url, title=title, released_by=dept["name"], folder=folder,
            publication_date=pub, file_link=url,
        ))

    if item_sel:
        for row in soup.select(item_sel):
            anchor = row.select_one(link_sel) if link_sel else row.find("a", href=True)
            if not anchor or not anchor.get("href"):
                continue
            if title_sel:
                title_node = row.select_one(title_sel)
                title = title_node.get_text(" ", strip=True) if title_node else anchor.get_text(" ", strip=True)
            else:
                title = anchor.get_text(" ", strip=True)
            if date_sel:
                date_node = row.select_one(date_sel)
                date_text = date_node.get_text(" ", strip=True) if date_node else row.get_text(" ", strip=True)
            else:
                date_text = row.get_text(" ", strip=True)
            add(title, anchor["href"], date_text)
        return items

    # 通用启发式：每个带文字的 <a>，日期在其所在行里
    for anchor in soup.find_all("a", href=True):
        title = anchor.get_text(" ", strip=True)
        if len(title) < 6:
            continue
        add(title, anchor["href"], _row_text(anchor))
    return items


def discover_list_urls(html: str, base_url: str, limit: int = 3) -> list[str]:
    """首页没有显式列表页时，按锚文本和路径猜“政策法规/规章”栏目。"""
    soup = BeautifulSoup(html, "html.parser")
    base_host = urlparse(base_url).netloc
    scored: dict[str, int] = {}
    for anchor in soup.find_all("a", href=True):
        text = re.sub(r"\s+", "", anchor.get_text(" ", strip=True))
        if not text or len(text) > 20 or not _COLUMN_RE.search(text):
            continue
        url = _abs_url(base_url, anchor["href"])
        if not url.startswith("http") or urlparse(url).netloc != base_host:
            continue
        score = 0
        if "规章" in text:
            score += 3
        if "法规" in text:
            score += 2
        if "政策" in text or "文件" in text:
            score += 1
        if _PATH_HINT_RE.search(url):
            score += 1
        if url == base_url or url.rstrip("/") == base_url.rstrip("/"):
            score -= 2
        if score > 0:
            scored[url] = max(scored.get(url, 0), score)
    ranked = sorted(scored, key=lambda u: scored[u], reverse=True)
    return ranked[:limit]


def page_url(list_url: str, dept: dict, page: int) -> str:
    template = dept.get("page_template")
    if template:
        return template.format(page=page)
    start = int(dept.get("page_start", 1) or 1)
    if page == start and "?" not in list_url:
        return list_url
    param = dept.get("page_param", "page") or "page"
    sep = "&" if "?" in list_url else "?"
    return f"{list_url}{sep}{param}={page}"


def _headers(url: str) -> dict:
    headers = {"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"}
    origin = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
    headers["Referer"] = origin + "/"
    return headers


class DeptSiteProvider(Provider):
    """详情页下载：HTML 原文交给 parse_file；题注缺失时用列表页公布日期兜底。"""

    def __init__(self, referer: str = "", cache: DownloadCache | None = None) -> None:
        super().__init__(cache)
        self.referer = referer

    async def fetch_document(self, item: LawItem) -> Path:
        headers = {"User-Agent": USER_AGENT}
        if self.referer:
            headers["Referer"] = self.referer
        return await self.cache.download(item.file_link, CacheType.HTML, headers=headers)

    async def note(self, item: LawItem) -> str:
        if item.publication_date:
            return f"（{to_cn(item.publication_date)}公布）"
        return ""


@dataclass
class ProbeResult:
    department: str
    url: str
    ok: bool
    count: int = 0
    samples: list[tuple[str, str | None]] = field(default_factory=list)
    error: str = ""


async def _fetch_list(url: str) -> str:
    return await net.get_text(url, headers=_headers(url))


async def probe_department(dept: dict, max_pages: int = 1) -> list[ProbeResult]:
    """只抓列表页，返回每个来源的候选数和样例，不下载正文。"""
    name = dept["name"]
    sources = list(dept.get("list_urls") or [])
    if not sources and dept.get("home"):
        try:
            home_html = await _fetch_list(dept["home"])
            sources = discover_list_urls(home_html, dept["home"])
        except Exception as e:  # 首页都打不开
            return [ProbeResult(name, dept.get("home", ""), False, error=f"首页抓取失败：{e}")]
    if not sources:
        return [ProbeResult(name, "", False, error="未配置列表页，首页也未发现规章栏目")]

    results: list[ProbeResult] = []
    for url in sources:
        for page in range(1, max_pages + 1):
            page_url_value = page_url(url, dept, page)
            try:
                html = await _fetch_list(page_url_value)
            except net.HTTPError as e:
                results.append(ProbeResult(name, page_url_value, False, error=f"HTTP {e.status}"))
                break
            except net.NetworkError as e:
                results.append(ProbeResult(name, page_url_value, False, error=str(e) or repr(e)))
                break
            items = extract_items(html, page_url_value, dept)
            results.append(ProbeResult(
                name, page_url_value, True, len(items),
                [(it.title, it.publication_date) for it in items[:8]],
            ))
            if not items:
                break
    return results


async def iter_department(dept: dict, known: dict, limit: int, max_pages: int,
                          result: "Result"):
    """异步产出某部门待下载的 LawItem；列表页错误写进 result.failures。"""
    from lawref.fetch.pipeline import is_known

    name = dept["name"]
    sources = list(dept.get("list_urls") or [])
    if not sources and dept.get("home"):
        try:
            home_html = await _fetch_list(dept["home"])
            sources = discover_list_urls(home_html, dept["home"])
        except Exception as e:
            result.failures.append((f"{name} 首页", f"抓取失败：{e}"))
            return
    if not sources:
        result.failures.append((f"{name} 列表页", "未配置列表页，首页也未发现规章栏目"))
        return

    produced = 0
    for source in sources:
        for page in range(1, max_pages + 1):
            url = page_url(source, dept, page)
            try:
                html = await _fetch_list(url)
            except net.HTTPError as e:
                if e.status == 404 and page > 1:
                    return
                result.failures.append((f"{name} 列表第{page}页", f"HTTP {e.status}"))
                return
            except net.NetworkError as e:
                result.failures.append((f"{name} 列表第{page}页", str(e) or repr(e)))
                return
            items = extract_items(html, url, dept)
            if not items:
                return
            for item in items:
                if is_known(item, known):
                    continue
                yield item
                produced += 1
                if limit and produced >= limit:
                    return


async def collect(config: dict, departments: list[dict] | None = None, limit: int = 0,
                  pages: int | None = None, jobs: int = 4) -> "Result":
    """逐部门抓取；每个部门独立 provider，失败不影响其他部门。"""
    from lawref.fetch.pipeline import Result, known_laws, run

    known = known_laws()
    result = Result()
    targets = departments if departments is not None else [
        d for d in config["departments"] if d.get("enabled", True)
    ]
    for dept in targets:
        if not dept.get("enabled", True):
            continue
        max_pages = pages or int(dept.get("max_pages", 2) or 2)
        referer = dept.get("home") or ""
        provider = DeptSiteProvider(referer=referer)
        await run(
            provider,
            iter_department(dept, known, limit, max_pages, result),
            jobs=jobs,
            result=result,
        )
    return result


def select_departments(config: dict, names: list[str]) -> list[dict]:
    """按部门名或目录名过滤；支持逗号分隔、模糊包含。"""
    if not names:
        return [d for d in config["departments"] if d.get("enabled", True)]
    wanted = {n.strip() for raw in names for n in raw.split(",") if n.strip()}
    matched: dict[str, dict] = {}
    hit_terms: set[str] = set()
    for dept in config["departments"]:
        name, folder = dept["name"], dept.get("folder", "")
        searchable = [name, folder, *dept.get("aliases", [])]
        for term in wanted:
            # 支持全称、目录名、别名，以及“市场监管”这类简称（别名是全称的子串）
            if any(term == s or term in s or s in term for s in searchable if s):
                matched[name] = dept
                hit_terms.add(term)
                break
    missing = wanted - hit_terms
    if missing:
        raise KeyError("、".join(sorted(missing)))
    return list(matched.values())
