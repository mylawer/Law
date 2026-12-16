from abc import ABC, abstractmethod
from pathlib import Path

from lawref.fetch.cache import DownloadCache
from lawref.fetch.models import LawItem


class Provider(ABC):
    """数据源：下载原文，给出写进文件的标题和头部。列表的检索条件各数据源不同，见各自的方法。"""

    # 列表页给出的是「网站发布日」而非令落款日的数据源，下载后要用正文题注的
    # 落款日覆盖文件名日期（决定入库 publish）。部门官网直采为 True；国家法律
    # 法规数据库/规章库的 gbrq 本身就是公布日，保持 False。
    prefer_caption_publish = False

    def __init__(self, cache: DownloadCache | None = None) -> None:
        self.cache = cache or DownloadCache()

    @abstractmethod
    async def fetch_document(self, item: LawItem) -> Path:
        """下载原文到缓存，返回文件路径。"""

    async def note(self, item: LawItem) -> str:
        """原文里没有题注时，由数据源给出的头部信息，格式同「（2020年…公布　自…起施行）」。"""
        return ""

    async def header_note(self, item: LawItem, parsed_note: str) -> str:
        """写进头部的信息：原文里解析出来的优先，没有时用数据源给的。"""
        return parsed_note or await self.note(item)

    def heading(self, item: LawItem) -> str:
        """文件里的 # 标题。"""
        return item.title
