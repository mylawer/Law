"""数据源：国家法律法规数据库（flk）、国家规章库（gov）、维基文库（wikisource）、部门官网直采（dept_sites）。"""
from .base import Provider
from .dept_sites import (
    DeptSiteProvider,
    ProbeResult,
    collect,
    discover_list_urls,
    extract_items,
    load_config,
    probe_department,
    select_departments,
)
from .flk import FlkQuery, NationalLawDatabaseProvider
from .gov import GovRegulationDatabaseProvider
from .wikisource import WikisourceProvider

__all__ = [
    "DeptSiteProvider",
    "FlkQuery",
    "GovRegulationDatabaseProvider",
    "NationalLawDatabaseProvider",
    "ProbeResult",
    "Provider",
    "WikisourceProvider",
    "collect",
    "discover_list_urls",
    "extract_items",
    "load_config",
    "probe_department",
    "select_departments",
]
