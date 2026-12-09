import unittest
from datetime import date

from lawref.fetch.sources import dept_sites
from lawref.paths import ROOT

DEPT = {
    "name": "测试部",
    "folder": "测试部",
    "home": "https://example.gov.cn/",
    "list_urls": [],
    "title_include": r"办法|规定|规则|细则|条例|决定|命令|标准|名录|目录|准则|规程|规范|公告",
    "title_exclude": r"征求意见|草案|解读|答记者问|通知$|批复|复函|意见$",
}


class DateTest(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(dept_sites.normalize_date("2024-01-05"), "2024-01-05")
        self.assertEqual(dept_sites.normalize_date("2024/1/5"), "2024-01-05")
        self.assertEqual(dept_sites.normalize_date("2024年1月5日"), "2024-01-05")
        self.assertEqual(dept_sites.normalize_date("2024.01.05"), "2024-01-05")

    def test_invalid(self):
        self.assertIsNone(dept_sites.normalize_date("没有日期"))
        self.assertIsNone(dept_sites.normalize_date("2024-13-40"))

    def test_short_yearless_date(self):
        # 审计署列表的 [09-24]：按当前年推断
        self.assertEqual(
            dept_sites.normalize_date("[09-24]", today=date(2026, 12, 9)),
            "2026-09-24",
        )
        # 推断出的日期明显在未来（超过 2 天误差），回退到上一年
        self.assertEqual(
            dept_sites.normalize_date("12-20", today=date(2026, 1, 5)),
            "2025-12-20",
        )
        self.assertEqual(
            dept_sites.normalize_date("12-16", today=date(2026, 12, 9)),
            "2025-12-16",
        )
        # 1–2 天内的未来日期视为时区/预发布误差，保留当年
        self.assertEqual(
            dept_sites.normalize_date("12-10", today=date(2026, 12, 9)),
            "2026-12-10",
        )
        # 紧贴汉字/数字的“1-2”不是日期（如“第1-2条”）
        self.assertIsNone(dept_sites.normalize_date("第1-2条", today=date(2026, 12, 9)))


class ExtractTest(unittest.TestCase):
    def test_heuristic_list(self):
        html = """
        <ul>
          <li><a href="/art/1.html">某行业管理办法（2024-02-01）</a><span>2024-02-01</span></li>
          <li><a href="/art/2.html">关于征求《另一办法》意见的通知</a><span>2024-03-01</span></li>
          <li><a href="/art/3.html">某行业实施细则</a><span>2024年3月2日</span></li>
        </ul>
        """
        items = dept_sites.extract_items(html, "https://example.gov.cn/list/", DEPT)
        self.assertEqual([i.title for i in items], ["某行业管理办法", "某行业实施细则"])
        self.assertEqual(items[0].publication_date, "2024-02-01")
        self.assertEqual(items[0].file_link, "https://example.gov.cn/art/1.html")
        self.assertEqual(items[0].folder, "部门规章/测试部")
        self.assertEqual(items[1].publication_date, "2024-03-02")

    def test_explicit_selectors(self):
        dept = {**DEPT, "item_selector": ".list li", "title_selector": "a",
                "date_selector": ".date", "link_selector": "a"}
        html = """
        <ul class="list">
          <li><a href="/a.html">某事项管理规定</a><span class="date">2023-05-06</span></li>
        </ul>
        """
        items = dept_sites.extract_items(html, "https://example.gov.cn/", dept)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "某事项管理规定")
        self.assertEqual(items[0].publication_date, "2023-05-06")

    def test_dedupe_and_skip_javascript(self):
        html = """
        <li><a href="/a.html">某专项管理办法</a><span>2024-01-01</span></li>
        <li><a href="/a.html">某专项管理办法</a><span>2024-01-01</span></li>
        <li><a href="javascript:void(0)">某事项管理规定</a></li>
        """
        items = dept_sites.extract_items(html, "https://example.gov.cn/", DEPT)
        self.assertEqual(len(items), 1)

    def test_nav_and_interpretation_noise(self):
        html = """
        <ul>
          <li><a href="/nav1.html">政府信息公开目录</a></li>
          <li><a href="/nav2.html">» 规范性文件</a></li>
          <li><a href="/read.html">《某专项管理办法》解读</a></li>
          <li><a href="/qa.html">负责人就《某实施细则》答记者问</a></li>
          <li><a href="/real.html">某专项管理办法</a><span>2026-01-02</span></li>
        </ul>
        """
        items = dept_sites.extract_items(html, "https://example.gov.cn/list/", DEPT)
        self.assertEqual([i.title for i in items], ["某专项管理办法"])

    def test_admin_regulation_order_excluded(self):
        # 国务院令是行政法规，不进入部门规章
        html = """
        <ul>
          <li><a href="/a.html">非银行支付机构监督管理条例(国务院令 第768号)</a></li>
          <li><a href="/b.html">某部门规章管理办法（部门令第131号）</a></li>
        </ul>
        """
        items = dept_sites.extract_items(html, "https://example.gov.cn/", DEPT)
        self.assertEqual([i.title for i in items], ["某部门规章管理办法（部门令第131号）"])

    def test_title_prefix_strip(self):
        dept = {
            **DEPT,
            "title_prefix": r"^\s*[一-龥、\s]{2,30}?令第\s*\d+\s*号\s*[-—]+\s*",
        }
        html = """
        <ul>
          <li><a href="/a.html">中华人民共和国财政部令第116号--注册会计师行业严重失信主体名单管理办法</a><span>2024-11-27</span></li>
          <li><a href="/b.html">中华人民共和国财政部 人力资源社会保障部令第117号 --全国社会保障基金境内投资管理办法</a><span>2026-12-07</span></li>
        </ul>
        """
        items = dept_sites.extract_items(html, "https://example.gov.cn/", dept)
        self.assertEqual(
            [i.title for i in items],
            ["注册会计师行业严重失信主体名单管理办法", "全国社会保障基金境内投资管理办法"],
        )

    def test_cdata_and_xml_script_island_unwrapped(self):
        # 国家知识产权局：列表嵌在 <script type="text/xml"> + CDATA 数据岛中
        html = """
        <script type="text/xml"><datastore>
        <recordset><record><![CDATA[
          <ul class="list">
            <li><a href="/a.html">专利优先审查管理办法（局令第85号）</a><span>2026-07-30</span></li>
          </ul>
        ]]></record></recordset>
        </datastore></script>
        <script>var x = 1; document.write("不会被当成链接");</script>
        """
        items = dept_sites.extract_items(html, "https://example.gov.cn/", DEPT)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "专利优先审查管理办法（局令第85号）")
        self.assertEqual(items[0].publication_date, "2026-07-30")

    def test_strip_trailing_promulgation_parenthetical(self):
        # 证监：锚文本把“公布/修订”题注整段包在标题里
        raw = ("中国证监会派出机构监管职责规定 （2015年10月29日证监会令第118号公布 "
               "根据2022年5月31日证监会令第199号《关于修改〈中国证监会派出机构监管职责规定〉的决定》修订）")
        self.assertEqual(dept_sites.clean_title(raw), "中国证监会派出机构监管职责规定")
        # 多层题注循环去除
        raw2 = "某办法（2010年1月1日公布 根据2018年3月1日修订 根据2024年5月1日修正）"
        self.assertEqual(dept_sites.clean_title(raw2), "某办法")
        # 题注内含嵌套括号（修订决定的令号）
        nested = ("医师外出会诊管理暂行规定 （2005年4月30日卫生部令第42号公布 "
                  "自2005年7月1日起施行 根据2026年6月5日《关于修改部分规章的决定》"
                  "（国家卫生健康委员会令第17号）修订）")
        self.assertEqual(dept_sites.clean_title(nested), "医师外出会诊管理暂行规定")
        # 无括号、日期直接跟令号/公布
        bare = "渔业港航监督行政处罚规定 2000年6月13日农业部令第34号公布，2025年修订"
        self.assertEqual(dept_sites.clean_title(bare), "渔业港航监督行政处罚规定")
        # 不含完整日期/公布词的版本标注必须保留
        self.assertEqual(dept_sites.clean_title("鼓励外商投资产业目录（2025年版）"),
                         "鼓励外商投资产业目录（2025年版）")
        self.assertEqual(dept_sites.clean_title("某管理办法（试行）"), "某管理办法（试行）")

    def test_title_attribute_preferred(self):
        # 可见文本被 CSS 截断时，使用更长的 title 属性
        html = """
        <ul>
          <li><a href="/a.html" title="某专项管理办法（完整标题）">某专项管...</a><span>2026-01-02</span></li>
        </ul>
        """
        items = dept_sites.extract_items(html, "https://example.gov.cn/", DEPT)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "某专项管理办法（完整标题）")

    def test_column_label_normative_files(self):
        html = """
        <ul>
          <li><a href="/nav.html">统计规范性文件</a></li>
          <li><a href="/real.html">某统计管理办法</a></li>
        </ul>
        """
        items = dept_sites.extract_items(html, "https://example.gov.cn/", DEPT)
        self.assertEqual([i.title for i in items], ["某统计管理办法"])

    def test_short_date_in_sibling_dd(self):
        # 审计署：标题 <dd> 与日期 <dd>[09-24]</dd> 相邻
        html = """
        <dl>
          <dd><a href="/a.html">中华人民共和国审计法实施条例</a></dd>
          <dd>[09-24]</dd>
        </dl>
        """
        items = dept_sites.extract_items(html, "https://example.gov.cn/", DEPT)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].publication_date, "2026-09-24")

    def test_date_in_adjacent_sibling(self):
        # 市场监管总局 jpaas 列表：标题和日期是相邻的两个 <li>
        html = """
        <ul>
          <li class="content"><a href="/a.html" title="某专项管理办法">某专项管理办法</a></li>
          <li class="time">2026-12-04</li>
          <li class="content"><a href="/b.html">另一行业实施细则</a></li>
          <li class="time">2026-07-22</li>
        </ul>
        """
        items = dept_sites.extract_items(html, "https://example.gov.cn/list/", DEPT)
        self.assertEqual([i.title for i in items], ["某专项管理办法", "另一行业实施细则"])
        self.assertEqual([i.publication_date for i in items], ["2026-12-04", "2026-07-22"])


class SourceConfigTest(unittest.TestCase):
    def test_normalize_sources(self):
        dept = {"list_urls": ["https://a/", {"url": "https://b/", "type": "jpaas", "page_size": 10}]}
        self.assertEqual(dept_sites.normalize_sources(dept), [
            {"url": "https://a/", "type": "html"},
            {"url": "https://b/", "type": "jpaas", "page_size": 10},
        ])

    def test_parse_jpaas_context(self):
        page = """
        <script id="x" url="/api-gateway/jpaas-publish-server/front/page/build/unit"
          queryData="{'parseType':'bulidstatic','webId':'w1','pageId':'p1','tagId':'内容区域'}"></script>
        """
        ctx = dept_sites.parse_jpaas_context(page, "https://x.gov.cn/col/")
        self.assertEqual(ctx["api"], "https://x.gov.cn/api-gateway/jpaas-publish-server/front/page/build/unit")
        self.assertEqual(ctx["qd"]["pageId"], "p1")
        self.assertEqual(ctx["qd"]["tagId"], "内容区域")
        self.assertEqual(ctx["referer"], "https://x.gov.cn/col/")

    def test_parse_jpaas_context_missing(self):
        with self.assertRaises(ValueError):
            dept_sites.parse_jpaas_context("<html></html>", "https://x.gov.cn/")


class PaginationTest(unittest.TestCase):
    def test_query_param(self):
        dept = {"page_param": "page", "page_start": 1}
        self.assertEqual(dept_sites.page_url("https://x.gov.cn/list/", dept, 1),
                         "https://x.gov.cn/list/")
        self.assertEqual(dept_sites.page_url("https://x.gov.cn/list/", dept, 2),
                         "https://x.gov.cn/list/?page=2")
        self.assertEqual(dept_sites.page_url("https://x.gov.cn/list/?a=1", dept, 2),
                         "https://x.gov.cn/list/?a=1&page=2")

    def test_template(self):
        dept = {"page_template": "https://x.gov.cn/list/index_{page}.html"}
        self.assertEqual(dept_sites.page_url("https://x.gov.cn/list/index.html", dept, 3),
                         "https://x.gov.cn/list/index_3.html")


class DiscoverTest(unittest.TestCase):
    def test_find_column(self):
        html = """
        <nav>
          <a href="/about/">机构简介</a>
          <a href="/fgs/">政策法规</a>
          <a href="/news/">新闻动态</a>
        </nav>
        """
        urls = dept_sites.discover_list_urls(html, "https://x.gov.cn/")
        self.assertEqual(urls, ["https://x.gov.cn/fgs/"])


class ConfigTest(unittest.TestCase):
    def test_all_folders_exist(self):
        cfg = dept_sites.load_config()
        root = ROOT / "部门规章"
        if not root.is_dir():
            self.skipTest("仓库目录不存在")
        disk = {p.name for p in root.iterdir() if p.is_dir()}
        missing = [d["folder"] for d in cfg["departments"] if d["folder"] not in disk]
        self.assertEqual(missing, [], f"配置里的目录在 部门规章/ 下不存在：{missing}")

    def test_disabled_have_reason(self):
        cfg = dept_sites.load_config()
        for d in cfg["departments"]:
            if not d.get("enabled", True):
                self.assertTrue(d.get("note"), f"{d['name']} 禁用但没写原因")

    def test_select_by_name_and_folder(self):
        cfg = dept_sites.load_config()
        picked = dept_sites.select_departments(cfg, ["市场监管"])
        self.assertEqual([d["name"] for d in picked], ["市场监督管理总局"])

    def test_dept_exclude_merges_with_default(self):
        cfg = dept_sites.load_config()
        by_name = {d["name"]: d for d in cfg["departments"]}
        moa = by_name["农业农村部"]
        # 部门自定义排除（公告号）与全局默认排除（通知/批复等）同时生效
        self.assertIn("公告", moa["title_exclude"])
        self.assertIn("通知", moa["title_exclude"])
        nhc = by_name["国家卫生健康委员会"]
        self.assertIn("国家标准", nhc["title_exclude"])
        self.assertIn("解读", nhc["title_exclude"])


if __name__ == "__main__":
    unittest.main()
