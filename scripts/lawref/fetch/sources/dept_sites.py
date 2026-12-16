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

import ast
import html as html_module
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
# 题注起始：左括号（可选）+ 完整年月日。题注常含嵌套括号（如“根据《决定》（令第X号）修订”），
# 无法用“匹配到最后一个右括号”的正则处理，因此改为从题注起始处整体截断。
_TITLE_META_START_RE = re.compile(
    r"[（(]?\s*(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日"
)
# 日期之后出现这些词，才认定是公布/修订题注，避免误删“（2025年版）”等版本标注。
_TITLE_META_KW_RE = re.compile(
    r"公布|发布|施行|修订|修正|修改|审议通过|批准|废止|重新公布|令第?\s*\d+\s*号"
)
# 无年份的短日期：[09-24]、09/24、9月24日。前后不能紧贴数字或汉字，
# 避免把“第1-2条”“1-2项”之类误判成日期。
_SHORT_DATE_RE = re.compile(
    r"(?<![\d\u4e00-\u9fa5])(\d{1,2})\s*[-/\.月]\s*(\d{1,2})\s*日?(?![\d\u4e00-\u9fa5])"
)
# 列表里常见的导航/栏目标题（精确匹配，去掉首尾箭头、间隔号后比较）
_NAV_TITLES = {
    "政府信息公开目录", "政府信息公开", "法律法规标准", "法律法规", "政策法规",
    "法规规章", "规章库", "规范性文件", "行政规范性文件", "通知公告", "信息公开目录",
    "政策解读", "更多", "首页", "返回首页", "网站地图", "当前位置", "专题专栏",
    "办事服务", "互动交流", "法规文件", "政策文件", "法规", "规章",
    # 相关链接/面包屑里的机构名，不会是规章标题
    "国家标准化管理委员会",
}
# “统计规范性文件”“XX规范性文件”这类纯栏目名（短、不含办法/规定等文种）
_NAV_LABEL_RE = re.compile(r"^[\u4e00-\u9fa5]{0,8}规范性文件$")
# 解读、答记者问、征求意见稿等不是规章正文的文章类型
_TITLE_NOISE_RE = re.compile(
    r"解读|答记者问|负责人就|一图读懂|图解|新闻发布会|在线访谈|"
    r"征求意见|意见征集|草案|送审稿"
)
# 国务院令是行政法规（顶层“行政法规”目录），不进部门规章直采
_ADMIN_ORDER_RE = re.compile(r"国务院令\s*第?\s*\d+\s*号")
_TITLE_STRIP_RE = re.compile(r"^[\s»>·•\-—_:：]+|[\s»>·•\-—_:：]+$")
# 首页自动发现栏目时，锚文本命中的关键词
_COLUMN_RE = re.compile(r"政策法规|法律法规|法规规章|规章库|规章|法规文件|政策文件|规范性文件|法规")
# 栏目链接路径里的提示词，用于给候选排序
_PATH_HINT_RE = re.compile(r"fgs|zcfg|fgwj|fg|law|regul|policy|zhengce|flfg", re.I)


def load_config(path: Path | str | None = None) -> dict:
    data = json.loads(Path(path or CONFIG_PATH).read_text(encoding="utf-8"))
    defaults = data.get("defaults", {})
    default_exclude = defaults.get("title_exclude")
    departments = []
    for dept in data.get("departments", []):
        merged = {**defaults, **dept}
        merged["list_urls"] = list(dept.get("list_urls") or [])
        # 部门自定义排除与全局排除取并集，避免自定义时覆盖默认过滤。
        dept_exclude = dept.get("title_exclude")
        if default_exclude and dept_exclude:
            merged["title_exclude"] = f"(?:{default_exclude})|(?:{dept_exclude})"
        departments.append(merged)
    return {"defaults": defaults, "departments": departments}


def normalize_date(text: str | None, today: date | None = None) -> str | None:
    """从一段文本里抽出第一个合法日期，返回 YYYY-MM-DD。

    支持完整年份日期；若只有 ``MM-DD``（如审计署列表的 ``[09-24]``），按当前年
    推断，若推断结果比今天晚 7 天以上则视为去年的日期。
    """
    if not text:
        return None
    m = _DATE_RE.search(text)
    if m:
        nums = re.findall(r"\d+", m.group())
        if len(nums) == 3:
            y, mo, d = (int(x) for x in nums)
            try:
                return date(y, mo, d).isoformat()
            except ValueError:
                pass
    m = _SHORT_DATE_RE.search(text)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        if not (1 <= mo <= 12 and 1 <= d <= 31):
            return None
        today = today or date.today()
        try:
            candidate = date(today.year, mo, d)
        except ValueError:
            return None
        # 允许 2 天的时区/预发布误差；明显在未来的短日期视为去年。
        if (candidate - today).days > 2:
            try:
                candidate = date(today.year - 1, mo, d)
            except ValueError:
                return None
        return candidate.isoformat()
    return None


def clean_title(text: str) -> str:
    title = re.sub(r"\s+", " ", text or "").strip()
    # 题注通常位于标题末尾，形如“名称 （YYYY年M月D日……公布/修订……）”，
    # 也可能无括号直接跟“YYYY年M月D日……令第X号公布”。取最后一个“日期+公布类关键词”
    # 的起始位置截断，兼容嵌套括号与括号后的下载链接等杂散文本。
    cut = None
    for m in _TITLE_META_START_RE.finditer(title):
        if not _TITLE_META_KW_RE.search(title[m.start():]):
            continue
        # 题注从第一个“公布/施行/修订”日期开始；其后的日期多为修订引用，不能再截断。
        start = m.start()
        # 若日期前是空白且更前面是左括号，把左括号一并去掉。
        j = start
        while j > 0 and title[j - 1] in " \t":
            j -= 1
        if j > 0 and title[j - 1] in "（(":
            start = j - 1
        cut = start
        break
    if cut is not None:
        title = title[:cut]
    title = _TITLE_STRIP_RE.sub("", title).strip()
    title = _TITLE_DATE_RE.sub("", title).strip()
    return title


def _anchor_title(anchor) -> str:
    """列表常用 CSS 截断可见文本，完整标题放在 title 属性；取更长者。"""
    text = anchor.get_text(" ", strip=True)
    attr = (anchor.get("title") or "").strip()
    if len(attr) > len(text):
        return attr
    return text


def _abs_url(base: str, href: str) -> str:
    return urljoin(base, href)


def _date_context(anchor, row=None) -> str:
    """标题所在行没有日期时，日期常是相邻的兄弟节点（如 <li>标题</li><li>2024-01-01</li>）。

    只在紧邻的几个元素兄弟里找，避免爬到整个 <ul> 后取到别的条目的日期。
    """
    if row is None:
        row = anchor.find_parent(["li", "tr", "dd", "dt", "div", "p", "td"])
    if row is None:
        return anchor.get_text(" ", strip=True)
    own = row.get_text(" ", strip=True)
    if normalize_date(own):
        return own
    parts = [own]
    for direction in ("next", "previous"):
        sib = getattr(row, f"find_{direction}_sibling")()
        steps = 0
        while sib is not None and steps < 3:
            if getattr(sib, "name", None):
                text = sib.get_text(" ", strip=True)
                parts.append(text)
                if normalize_date(text):
                    return " ".join(parts)
            sib = getattr(sib, f"find_{direction}_sibling")()
            steps += 1
    return " ".join(parts)


_DATA_SCRIPT_TYPE_RE = re.compile(
    r'type\s*=\s*["\']?\s*(?:text/xml|text/template|text/html|application/(?:json|xml))',
    re.I,
)
_SCRIPT_BLOCK_RE = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.S | re.I)


def _unwrap_data_scripts(html: str) -> str:
    """解包数据岛脚本（text/xml、application/json 等），移除可执行 JS。

    部分政府站（如国家知识产权局 jpage）把列表 HTML 放在
    ``<script type="text/xml"><datastore>...`` 中，BeautifulSoup 会把
    script 内容当作原始文本，导致内部链接无法解析。
    """

    def repl(m: re.Match) -> str:
        attrs, inner = m.group(1), m.group(2)
        if _DATA_SCRIPT_TYPE_RE.search(attrs):
            return inner
        return ""

    return _SCRIPT_BLOCK_RE.sub(repl, html)


def extract_items(html: str, base_url: str, dept: dict) -> list[LawItem]:
    """从列表页 HTML 抽取规章条目。选择器缺失时走通用启发式。"""
    # 先解包 script 数据岛，再剥离 CDATA 标记，否则内部 <a> 不会被解析成节点。
    html = _unwrap_data_scripts(html)
    html = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", html, flags=re.S)
    soup = BeautifulSoup(html, "html.parser")
    folder = f"部门规章/{dept['folder']}"
    include = re.compile(dept.get("title_include") or r".")
    exclude = re.compile(dept.get("title_exclude") or r"(?!)")
    title_prefix = re.compile(dept.get("title_prefix") or r"(?!)")
    item_sel = dept.get("item_selector")
    title_sel = dept.get("title_selector")
    date_sel = dept.get("date_selector")
    link_sel = dept.get("link_selector")

    items: list[LawItem] = []
    seen: set[str] = set()

    def add(title: str, href: str, date_text: str) -> None:
        title = clean_title(title)
        # 部门列表常见的“中华人民共和国财政部令第116号--”前缀清洗
        title = title_prefix.sub("", title, count=1)
        title = re.sub(r"^[\s\-—_:：]+", "", title).strip()
        bare = _TITLE_STRIP_RE.sub("", title)
        if (len(title) < 6 or bare in _NAV_TITLES or _NAV_LABEL_RE.match(bare)
                or _TITLE_NOISE_RE.search(title) or _ADMIN_ORDER_RE.search(title)
                or not include.search(title) or exclude.search(title)):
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
                title = title_node.get_text(" ", strip=True) if title_node else _anchor_title(anchor)
            else:
                title = _anchor_title(anchor)
            if date_sel:
                date_node = row.select_one(date_sel)
                date_text = date_node.get_text(" ", strip=True) if date_node else row.get_text(" ", strip=True)
            else:
                date_text = _date_context(anchor, row)
            add(title, anchor["href"], date_text)
        return items

    # 通用启发式：每个带文字的 <a>，日期在其所在行或相邻兄弟里
    for anchor in soup.find_all("a", href=True):
        title = _anchor_title(anchor)
        if len(title) < 6:
            continue
        add(title, anchor["href"], _date_context(anchor))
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


def normalize_sources(dept: dict) -> list[dict]:
    """list_urls 支持字符串（普通 HTML 列表页）或对象（如 jpaas 接口）。"""
    sources: list[dict] = []
    for item in dept.get("list_urls") or []:
        if isinstance(item, str):
            sources.append({"url": item, "type": "html"})
        elif isinstance(item, dict) and item.get("url"):
            sources.append({"type": "html", **item})
    return sources


# jpaas（拓尔思/开普云系）政府站：列表页内嵌 queryData，请求 build/unit 返回 data.html
_JPAAS_API_RE = re.compile(r'url="([^"]*build/unit[^"]*)"')
_JPAAS_QD_RE = re.compile(r'queryData="([^"]*)"')


def parse_jpaas_context(page_html: str, column_url: str) -> dict:
    """从栏目静态页里解析 build/unit 接口地址和 queryData（webId/pageId/tplSetId 等）。"""
    api_m = _JPAAS_API_RE.search(page_html)
    qd_m = _JPAAS_QD_RE.search(page_html)
    if not api_m or not qd_m:
        raise ValueError("页面中未找到 jpaas build/unit 接口或 queryData")
    query_data = ast.literal_eval(html_module.unescape(qd_m.group(1)))
    return {
        "api": urljoin(column_url, api_m.group(1)),
        "qd": query_data,
        "referer": column_url,
    }


async def jpaas_context(column_url: str) -> dict:
    page_html = await _fetch_list(column_url)
    return parse_jpaas_context(page_html, column_url)


async def jpaas_page(ctx: dict, page: int, page_size: int = 20) -> str:
    params = dict(ctx["qd"])
    params["paramJson"] = json.dumps(
        {"pageNo": page, "pageSize": page_size}, ensure_ascii=False
    )
    payload = await net.get_json(
        "GET", ctx["api"], params=params,
        headers={"User-Agent": USER_AGENT, "Referer": ctx["referer"],
                 "X-Requested-With": "XMLHttpRequest"},
    )
    data = payload.get("data")
    if isinstance(data, dict):
        return data.get("html") or ""
    return ""


async def fetch_source_page(src: dict, dept: dict, page: int, ctx: dict | None = None):
    """抓一个来源的第 page 页，返回 (用于相对链接的 base_url, HTML, 可复用的接口上下文)。"""
    url = src["url"]
    if src.get("type") == "jpaas":
        if ctx is None:
            ctx = await jpaas_context(url)
        html = await jpaas_page(ctx, page, int(src.get("page_size", 20) or 20))
        return url, html, ctx
    page_url_value = page_url(url, dept, page)
    html = await _fetch_list(page_url_value)
    return page_url_value, html, None


class DeptSiteProvider(Provider):
    """详情页下载：HTML 原文交给 parse_file；题注缺失时用列表页公布日期兜底。"""

    # 官网列表页日期是「挂网日」，常晚于令落款日（如 131 号令 10-30 公布、12-04 挂网）。
    # 公布日一律取正文题注的落款日，不用列表页日期。
    prefer_caption_publish = True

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
    sources = normalize_sources(dept)
    if not sources and dept.get("home"):
        try:
            home_html = await _fetch_list(dept["home"])
            discovered = discover_list_urls(home_html, dept["home"])
            sources = [{"url": u, "type": "html"} for u in discovered]
        except Exception as e:  # 首页都打不开
            return [ProbeResult(name, dept.get("home", ""), False, error=f"首页抓取失败：{e}")]
    if not sources:
        return [ProbeResult(name, "", False, error="未配置列表页，首页也未发现规章栏目")]

    results: list[ProbeResult] = []
    for src in sources:
        ctx = None
        for page in range(1, max_pages + 1):
            try:
                page_url_value, html, ctx = await fetch_source_page(src, dept, page, ctx)
            except net.HTTPError as e:
                results.append(ProbeResult(name, src["url"], False, error=f"HTTP {e.status}"))
                break
            except net.NetworkError as e:
                results.append(ProbeResult(name, src["url"], False, error=str(e) or repr(e)))
                break
            except Exception as e:  # 接口解析失败等
                results.append(ProbeResult(name, src["url"], False, error=f"{type(e).__name__}: {e}"))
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
                          result: Result):
    """异步产出某部门待下载的 LawItem；列表页错误写进 result.failures。"""
    from lawref.fetch.pipeline import is_known

    name = dept["name"]
    sources = normalize_sources(dept)
    if not sources and dept.get("home"):
        try:
            home_html = await _fetch_list(dept["home"])
            discovered = discover_list_urls(home_html, dept["home"])
            sources = [{"url": u, "type": "html"} for u in discovered]
        except Exception as e:
            result.failures.append((f"{name} 首页", f"抓取失败：{e}"))
            return
    if not sources:
        result.failures.append((f"{name} 列表页", "未配置列表页，首页也未发现规章栏目"))
        return

    produced = 0
    for src in sources:
        ctx = None
        for page in range(1, max_pages + 1):
            try:
                url, html, ctx = await fetch_source_page(src, dept, page, ctx)
            except net.HTTPError as e:
                if e.status == 404 and page > 1:
                    break
                result.failures.append((f"{name} 列表第{page}页", f"HTTP {e.status}"))
                break
            except net.NetworkError as e:
                result.failures.append((f"{name} 列表第{page}页", str(e) or repr(e)))
                break
            except Exception as e:  # 接口解析失败等
                result.failures.append((f"{name} 列表第{page}页", f"{type(e).__name__}: {e}"))
                break
            items = extract_items(html, url, dept)
            if not items:
                break
            for item in items:
                if is_known(item, known):
                    continue
                yield item
                produced += 1
                if limit and produced >= limit:
                    return


async def collect(config: dict, departments: list[dict] | None = None, limit: int = 0,
                  pages: int | None = None, jobs: int = 4) -> Result:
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
