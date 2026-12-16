import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lawref.fetch import pipeline
from lawref.fetch.models import LawItem, Page
from lawref.fetch.sources import FlkQuery, NationalLawDatabaseProvider, Provider, flk
from lawref.parse.base import ParsedDocument

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class FlkRequestTest(unittest.IsolatedAsyncioTestCase):
    """检索条件拼成的请求，和改成 FlkQuery 之前的一样。"""

    async def payload(self, call):
        with mock.patch("lawref.fetch.net.get_json", return_value={"rows": [], "total": 0}) as get_json:
            await call(NationalLawDatabaseProvider())
        return get_json.call_args.args[1], get_json.call_args.kwargs["json"]

    async def test_list(self):
        query = FlkQuery(categories=flk.LOCAL_REGULATIONS, lawmakers=(170,))
        url, payload = await self.payload(lambda p: p.search(query, 2))
        self.assertTrue(url.endswith("/law-search/search/list"))
        self.assertEqual(payload, {
            "searchRange": 1, "sxrq": [], "gbrq": [], "searchType": 2, "sxx": [4, 3], "gbrqYear": [],
            "flfgCodeId": [230], "zdjgCodeId": [170], "searchContent": "",
            "orderByParam": {"order": "gbrq", "sort": "DESC"}, "pageNum": 2, "pageSize": 20})

    async def test_title_fallback(self):
        query = FlkQuery(categories=(), validity=flk.ALL_VALIDITY, keyword="某法", search_type=flk.TITLE_SEARCH)
        _, payload = await self.payload(lambda p: p.search(query, page_size=50))
        self.assertEqual((payload["searchType"], payload["sxx"], payload["flfgCodeId"], payload["searchContent"],
                          payload["pageSize"]), (1, [4, 3, 2, 1], [], "某法", 50))

    async def test_high_search(self):
        url, payload = await self.payload(lambda p: p.search_title("监狱法"))
        self.assertTrue(url.endswith("/law-search/highSearch/highSearch"))
        self.assertEqual(payload, {
            "dataList": [{"fieldName": "title", "values": ["监狱法"], "link": 0, "searchType": 1, "index": 0}],
            "orderByParam": {}, "pageNum": 1, "pageSize": 20})

    def test_page(self):
        page = NationalLawDatabaseProvider._page({"total": 1, "rows": [{
            "bbbs": "abc", "title": "中华人民共和国<em>监狱</em>法", "zdjgName": "全国人大常委会",
            "gbrq": "2012-10-26", "sxrq": "2013-01-01", "flxz": "法律", "flfgCodeId": 120}]})
        item = page.items[0]
        self.assertEqual((page.total, item.id, item.title, item.folder, item.publication_date),
                         (1, "abc", "中华人民共和国监狱法", "法律", "2012-10-26"))


class FakeProvider(Provider):
    """监狱法返回 fixture 里的 Word 原文，其余的下载失败。"""

    async def fetch_document(self, item: LawItem) -> Path:
        if item.short_title != "监狱法":
            raise TimeoutError()
        return FIXTURES / "监狱法.docx"


PRISON_LAW = "中华人民共和国监狱法"


def item(title, date="2012-10-26", folder="法律"):
    return LawItem(id=title, title=title, released_by="", folder=folder, publication_date=date)


class PipelineTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        patcher = mock.patch.object(pipeline, "OUT_DIR", self.out)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    async def test_run(self):
        result = await pipeline.run(FakeProvider(), [item(PRISON_LAW), item("某条例")], jobs=2)
        self.assertEqual(result.written, [self.out / "法律/监狱法(2012-10-26).md"])
        want = (FIXTURES / "监狱法.md").read_text(encoding="utf-8").strip()
        self.assertEqual(result.written[0].read_text(encoding="utf-8").strip(), want)
        # 超时之类的异常 str() 是空的，用 repr
        self.assertEqual(result.failures, [("某条例", "下载失败：TimeoutError()")])

    async def test_place(self):
        place = lambda i: Path("北京地方法规/地方性法规/北京") / pipeline.item_filename(i)  # noqa: E731
        result = await pipeline.run(FakeProvider(), [item(PRISON_LAW)], place=place)
        self.assertEqual(result.written, [self.out / "北京地方法规/地方性法规/北京/监狱法(2012-10-26).md"])

    async def test_run_pages(self):
        pages = {1: [item("国务院关于修改部分行政法规的决定"), item(PRISON_LAW)], 2: [item(PRISON_LAW, "2000-01-01")], 3: []}
        requested = []

        async def list_page(n):
            requested.append(n)
            return Page(total=3, items=pages[n])

        with mock.patch.object(pipeline, "known_laws", return_value={"监狱法": {"2000-01-01"}}):
            result = await pipeline.run_pages(FakeProvider(), list_page)
        # 决定不下载，2000 年的版本已收录
        self.assertEqual([p.name for p in result.written], ["监狱法(2012-10-26).md"])
        self.assertEqual(requested, [1, 2, 3])

    async def test_run_pages_limit(self):
        async def list_page(n):
            return Page(total=2, items=[item(PRISON_LAW), item("某条例")])

        with mock.patch.object(pipeline, "known_laws", return_value={}):
            result = await pipeline.run_pages(FakeProvider(), list_page, limit=1)
        self.assertEqual(len(result.written) + len(result.failures), 1)


class DeptCaptionDateTest(unittest.IsolatedAsyncioTestCase):
    """公布日取正文题注落款日，不取官网列表页的挂网日（如 131 号令 10-30 公布、12-04 挂网）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        patcher = mock.patch.object(pipeline, "OUT_DIR", self.out)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def fake_doc(self, note):
        return ParsedDocument(title="涉企收费违法行为处理办法", note=note,
                              lines=["第一条　为加强收费管理，制定本办法。"])

    async def run_item(self, note, listed="2026-12-04", prefer=True):
        class P(Provider):
            prefer_caption_publish = prefer

            async def fetch_document(self, item):
                return FIXTURES / "监狱法.docx"

        it = LawItem(id="x", title="涉企收费违法行为处理办法", released_by="", folder="部门规章")
        it.publication_date = listed
        with mock.patch.object(pipeline, "parse_file", return_value=self.fake_doc(note)):
            out = await pipeline.process_item(P(), it)
        return out

    async def test_site_date_replaced_by_caption(self):
        note = "（2026年10月30日国家市场监督管理总局令第131号公布，自2027年1月1日起施行）"
        out = await self.run_item(note)
        self.assertEqual(out.name, "涉企收费违法行为处理办法(2026-10-30).md")

    async def test_amended_caption_keeps_listed_date(self):
        # 修正本题注含旧令公布+新令修正两个日期，题注解析会取错的旧日期，故保留列表页日期
        note = "（2025年2月28日国家市场监督管理总局令第99号公布 根据2026年10月16日国家市场监督管理总局令第130号修正）"
        out = await self.run_item(note, listed="2026-11-06")
        self.assertEqual(out.name, "涉企收费违法行为处理办法(2026-11-06).md")

    async def test_other_source_keeps_own_date(self):
        # 非部门官网来源（如法规库 gbrq）本来就是公布日，不受题注覆盖影响
        note = "（2026年10月30日国家市场监督管理总局令第131号公布）"
        out = await self.run_item(note, listed="2026-12-04", prefer=False)
        self.assertEqual(out.name, "涉企收费违法行为处理办法(2026-12-04).md")
