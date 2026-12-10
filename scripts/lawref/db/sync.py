"""`laws db update`：让数据库与法规文件保持一致，每一步一个函数，update 在一个事务里依次执行。"""
import itertools
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

from lawref.db.analysis import (
    BASIS_TARGET_LEVELS,
    body_similarity,
    content_flags,
    decision_listed_date,
    effective_date,
    extract_abolished_law_names,
    extract_basis_law_names,
    extract_decision_abolished_names,
    extract_decision_amended_names,
    extract_implemented_law_names,
    extract_order_numbers,
    get_law_level_by_folder,
    is_rename_replacement,
    is_renamed_amendment,
)
from lawref.db.models import FOREVER, UNKNOWN_EXPIRY, Category, Law, LawFlag, Relationship
from lawref.db.store import Database
from lawref.document import INFO_END, split_filename, split_stem

# 部门规章目录的顺序：国家规章库的部门列表（国务院机构序列），目录名按仓库里的写法
DEPARTMENT_ORDER = [
    "外交部", "国家发展和改革委员会", "教育部", "科学技术部", "工业和信息化部", "国家民族事务委员会",
    "公安部", "国家安全部", "民政部", "司法部", "财政部", "人力资源社会保障部", "自然资源部", "生态环境部",
    "住房和城乡建设部", "交通运输部", "水利部", "农业农村部", "商务部", "文化和旅游部", "国家卫生健康委员会",
    "退役军人事务部", "应急管理部", "中国人民银行", "审计署", "国务院国有资产监督管理委员会", "海关总署",
    "国家税务总局", "市场监督管理总局", "国家金融监督管理总局", "中国银行保险监督管理委员会",
    "中国证券监督管理委员会", "国家广播电视总局", "国家体育总局", "国家统计局", "国家知识产权局",
    "国家国际发展合作署", "国家医疗保障局", "国家机关事务管理局", "国家新闻出版署", "国家版权局",
    "国家宗教事务局", "国家互联网信息办公室", "中国气象局", "国家国防科技工业局", "国家林业和草原局",
    "国家档案局", "国家保密局", "国家密码管理局", "国家电影局", "中国地震局",
]
DEPARTMENT_ORDER_START = 500
DEPARTMENT_ORDER_UNKNOWN = 599


def update(db: Database) -> dict[str, int]:
    """依次执行各步，返回各项计数。关系每次重建；中途出错整个回滚。"""
    with db.db.atomic():
        Relationship.delete().execute()
        count = sync_files(db)
        count["versions"] = update_versions(db)
        update_dlc_category(db)
        update_department_categories(db)
        count["invalidated"] = invalidate_laws(db)
        count["restored"] = restore_unexplained_expiry(db)
        update_amendments(db)
        update_implementations(db)
        # 用到上面生成的关系，放在最后
        count["flags"] = update_flags(db)
        for type in Relationship.TYPES:
            count[type] = Relationship.select().where(Relationship.type == type).count()
    return count


def sync_files(db: Database) -> dict[str, int]:
    """新文件入库；文件移动后同步目录和层级；报告找不到文件的记录。"""
    categories = {c.id: c for c in Category.select()}
    laws = list(Law.select())
    count = {"laws": len(laws), "created": 0, "moved": 0, "updated": 0, "filenames": 0,
             "renamed": 0, "dateless": 0, "missing": 0, "unindexed": 0}

    claimed: dict[Path, Law] = {}
    missing: list[Law] = []
    for law in laws:
        path = db.resolve(law, categories)
        if path is None:
            missing.append(law)
            continue
        if path in claimed:
            print(f"⚠️ {law} 与 {claimed[path]} 指向同一个文件 {path.relative_to(db.lookup_path)}")
            continue
        claimed[path] = law
        # 文件名没有日期的（民法典、刑法、案例等）是手工入库的，层级也是手工设的
        if split_stem(path.stem)[1] is None:
            continue
        level = get_law_level_by_folder(path.parent.relative_to(db.lookup_path))
        changed = False
        if law.level != level:
            law.level = level
            changed = True
        # filename 显式写成 md 去扩展名的文件名；官网重发改了日期时，这里同步成新文件名
        if law.filename != path.stem:
            law.filename = path.stem
            count["filenames"] += 1
            changed = True
        if changed:
            law.save()
            count["updated"] += 1

    for path in db.law_files():
        if path in claimed:
            continue
        rel = path.relative_to(db.lookup_path)
        name, publish = split_stem(path.stem)
        folder = rel.parent
        category = Category.get_or_create_category(folder)
        level = get_law_level_by_folder(folder)
        if publish is None:
            # 设区的市地方性法规往往只有「通过/批准」，官网不给公布日，文件名就带不上日期。
            # 这类仍按无日期入库，publish 留空，不拿通过日冒充公布日；同名再出现第二份时
            # 无从区分版本，仍然不入库。
            content = path.read_text(encoding="utf-8")
            head = content.partition("<!-- INFO END -->")[0]
            if not head.startswith("# ") or any(
                    law.name == name and law.publish is None for law in claimed.values()):
                print(f"⚠️ 文件名没有日期，没有入库：{rel}")
                count["unindexed"] += 1
                continue
            claimed[path] = Law.create(name=name, publish=None, category_id=category.id,
                                       level=level, filename=path.stem,
                                       valid_from=effective_date(content, None))
            count["dateless"] += 1
            print(f"➕ 无公布日，按无日期入库：{rel}")
            continue

        same = [law for law in missing if law.name == name and law.publish == publish]
        if len(same) == 1:
            law = same[0]
            missing.remove(law)
            law.category_id = category.id
            law.level = level
            law.save()
            count["moved"] += 1
            print(f"↪️ {law} 移到了 {folder}")
            continue
        # 官网重发、文件名日期被纠正：同名同目录、旧记录找不到文件，且该目录下只有这一个
        # 同名日期版本时，视为同一部法改名/改日期，沿用原 id，只更新 publish 与 filename。
        same_name = [law for law in missing
                     if law.name == name and law.category_id == category.id]
        if len(same_name) == 1:
            siblings = [f for f in path.parent.glob("*.md")
                        if split_filename(f.name)[0] == name]
            if len(siblings) == 1:
                law = same_name[0]
                missing.remove(law)
                law.category_id = category.id
                law.level = level
                law.publish = publish
                law.valid_from = effective_date(path.read_text(encoding="utf-8"), publish)
                law.filename = path.stem
                law.save()
                claimed[path] = law
                count["renamed"] += 1
                print(f"✏️ {law} 日期/文件名纠正为 {rel.name}")
                continue
        if any(law.name == name and law.publish == publish for law in claimed.values()):
            print(f"⚠️ 与已有记录同名同日期，没有入库：{rel}")
            count["unindexed"] += 1
            continue
        claimed[path] = Law.create(name=name, publish=publish, category_id=category.id,
                                   level=level, filename=path.stem)
        count["created"] += 1

    for law in missing:
        print(f"⚠️ 找不到文件：{law}（{categories[law.category_id].folder if law.category_id in categories else '目录不存在'}）")
    count["missing"] = len(missing)
    return count


def update_flags(db: Database) -> int:
    """按修订关系和文件写入 law.flags，返回改动的条数。

    历史按修订链算（同一部法规的各个版本相同），和 App 的判断一致：
    修订链由 supersedes 连起来，链的根是最早的版本。
    """
    laws = list(Law.select())

    previous = {r.source_id: r.target_id
                for r in Relationship.select().where(Relationship.type == Relationship.SUPERSEDES)}

    def root(id):
        seen = {id}
        # 数据有环时停在环上
        while id in previous and previous[id] not in seen:
            id = previous[id]
            seen.add(id)
        return id

    roots = {law.id: root(law.id) for law in laws}
    chain_size = Counter(roots.values())

    files = {law.id: path for law, path in db.resolved_laws()}
    changed = 0
    for law in laws:
        flags = LawFlag(0)
        if chain_size[roots[law.id]] > 1:
            flags |= LawFlag.HISTORY
        if path := files.get(law.id):
            has_toc, has_info = content_flags(path.read_text(encoding="utf-8"))
            if has_toc:
                flags |= LawFlag.TOC
            if has_info:
                flags |= LawFlag.INFO
        if law.flags != flags:
            law.flags = int(flags)
            law.save()
            changed += 1
    return changed


_HEADER_DATE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")


def _header_date(text: str) -> str | None:
    """题注里的第一个日期：通过、批准或公布。只作版本排序用。"""
    match = _HEADER_DATE.search(text.partition(INFO_END)[0])
    return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}" if match else None


def update_versions(db: Database) -> int:
    """所有法规写入生效日期；同名多个版本时，上一版本在下一版本生效时失效。"""
    categories = {c.id: c for c in Category.select()}
    changed = set()
    groups = defaultdict(list)
    contents: dict[str, str] = {}
    # 同一部法的版本排序键：公布日 > 施行日 > 题注里第一个日期（通过/批准）。
    # 后两者只用于排序，不写进 publish，页面上不会出现假的公布日期。
    order: dict = {}
    all_laws = list(Law.select())
    for law in all_laws:
        groups[law.name].append(law)
        if path := db.resolve(law, categories):
            text = path.read_text(encoding="utf-8")
            contents[law.id] = text
            valid_from = effective_date(text, law.publish)
            # 已有的值多数来自法规库的施行日期，修正版的施行日期往往不在正文里，所以保留。
            # 只补空值，以及更正「取了发布日期、正文却写明更晚施行」的旧结果。
            stale = bool(law.publish and law.valid_from == law.publish and valid_from and valid_from > law.publish)
            if valid_from and (law.valid_from is None or stale):
                law.valid_from = valid_from
                changed.add(law)
            order[law.id] = law.publish or law.valid_from or _header_date(text)

    for name, laws in groups.items():
        for law in laws:
            if law.ver != len(laws):
                law.ver = len(laws)
                changed.add(law)
        if len(laws) < 2:
            continue
        if len({law.level for law in laws}) > 1:
            print(f"Warning: laws with multiple versions but different levels: {name}")
            continue
        if any(law.publish is None for law in laws):
            # 设区的市有「只有通过/批准、没有公布日」的版本，publish 为空。它仍有施行日，
            # 按施行日参与排序；连施行日也没有的那一版无从定位，整组不排。
            print(f"Warning: laws with multiple versions but some has no publish date: {name}")
            if any(order.get(law.id) is None for law in laws):
                continue
        laws.sort(key=lambda x: (order[x.id], x.publish or ""))
        for previous, law in itertools.pairwise(laws):
            Relationship.relate(law, previous, Relationship.SUPERSEDES, law.valid_from)
            # 旧版有效到新版施行日的前一天；新版尚未施行也照此处理（公布到施行之间旧法仍有效）
            if law.valid_from:
                last_valid = (date.fromisoformat(law.valid_from) - timedelta(days=1)).isoformat()
                # 新版施行日不晚于旧版施行日（常见于同一版本被按「审议通过日/网站发布日」
                # 重复收录）：写前一天会得到早于旧版施行日的空区间。不自动改，保留原值并
                # 告警，待人工确认公布日、合并重复文件后重跑。
                if previous.valid_from and last_valid < previous.valid_from:
                    print(f"⚠️ {previous.name}({previous.publish}) 与 {law.publish} "
                          f"施行日相同或倒挂（{previous.valid_from} / {law.valid_from}），"
                          f"疑似同一版本重复公布，未自动改写 valid_to，待人工确认")
                    continue
                if previous.valid_to != last_valid:
                    previous.valid_to = last_valid
                    changed.add(previous)
                    print(f"✅ {previous} 失效于 {last_valid}（{law.valid_from} 施行前一天）")

    link_renamed_versions(all_laws, contents, changed)

    for law in changed:
        law.save()
    return len(changed)


def link_renamed_versions(laws: list[Law], contents: dict[str, str], changed: set) -> None:
    """改名型修正：同机关同令号、名称不同但正文高度重合的新旧版本，按同一部法的版本链衔接。

    例如《建设项目环境影响评价文件分级审批规定》2026 年修正时更名为
    《建设项目生态环境影响评价文件分级审批规定》，题注仍保留「环境保护部令第5号」。
    名称不同导致 update_versions 的同名分组接不上，这里按令号+正文重合度补链。
    """
    by_order: dict[tuple, list[Law]] = defaultdict(list)
    for law in laws:
        text = contents.get(law.id)
        if not text or not law.publish:
            continue
        for token in extract_order_numbers(text):
            by_order[(law.level, law.category_id, token)].append(law)

    for candidates in by_order.values():
        if len({law.name for law in candidates}) < 2:
            continue
        candidates.sort(key=lambda x: x.publish)
        for previous, current in itertools.pairwise(candidates):
            if previous.name == current.name:
                continue
            similarity = body_similarity(contents.get(previous.id, ""),
                                         contents.get(current.id, ""))
            if not is_renamed_amendment(same_order_number=True,
                                        different_name=previous.name != current.name,
                                        similarity=similarity):
                continue
            Relationship.relate(current, previous, Relationship.SUPERSEDES, current.valid_from)
            # 令号簇里的每个发布版本都属于同一条沿革链；多版本时 ver 取簇内版本数
            chain_size = len(candidates)
            for law in (previous, current):
                if (law.ver or 1) < chain_size:
                    law.ver = chain_size
                    changed.add(law)
            if not current.valid_from:
                continue
            last_valid = (date.fromisoformat(current.valid_from) - timedelta(days=1)).isoformat()
            if previous.valid_from and last_valid < previous.valid_from:
                print(f"⚠️ 改名链 {previous.name}({previous.publish}) 与 {current.publish} "
                      f"施行日倒挂（{previous.valid_from} / {current.valid_from}），未改写 valid_to")
                continue
            if previous.valid_to != last_valid:
                previous.valid_to = last_valid
                changed.add(previous)
                print(f"✅ {previous} 改名替代，失效于 {last_valid}（{current.valid_from} 施行前一天）")


def update_dlc_category(db: Database):
    """DLC 只有一个目录，在 App 里作为「地方法规」分组下的子目录显示。"""
    if not db.is_dlc:
        return
    categories = Category.select()
    assert len(categories) == 1
    category = categories[0]

    changed = False

    if not category.isSubFolder:
        print("Setting subfolder to True")
        category.isSubFolder = True
        changed = True

    if not category.group:
        print("Setting group to 地方法规")
        category.group = "地方法规"
        changed = True

    if changed:
        category.save()


def update_department_categories(db: Database):
    """部门规章下每个部门一个目录，按 DEPARTMENT_ORDER 排序，不在列表里的排在最后。"""
    for category in Category.select().where(Category.folder.startswith("部门规章/")):
        department = category.folder.split("/")[1]
        order = DEPARTMENT_ORDER_START + DEPARTMENT_ORDER.index(department) \
            if department in DEPARTMENT_ORDER else DEPARTMENT_ORDER_UNKNOWN
        changed = category.order != order or category.group != "部门规章" or not category.isSubFolder
        if changed:
            category.order, category.group, category.isSubFolder = order, "部门规章", True
            category.save()


def update_amendments(db: Database):
    """修改法规的决定 → 被修改的法规。

    指向决定施行前已发布的最新版本，也就是修改前的那一版；库里只收了之后的版本时，指向最早的那一版。
    """
    by_name = defaultdict(list)
    for law in Law.select():
        by_name[law.name].append(law)
    for law, path in db.resolved_laws():
        if "决定" not in law.name or "修改" not in law.name:
            continue
        date = law.valid_from or law.publish
        # 修改后的新版本常和决定同一天发布、晚几天施行，所以按决定的发布日期找修改前的版本
        published = law.publish or date
        for name in extract_decision_amended_names(path.read_text(encoding="utf-8")):
            versions = sorted(by_name.get(name, []), key=lambda v: v.publish or "")
            before = [v for v in versions if v.publish and published and v.publish < published]
            target = before[-1] if before else (versions[0] if versions else None)
            if target and target.id != law.id:
                Relationship.relate(law, target, Relationship.AMENDS, date)


def restore_unexplained_expiry(db: Database) -> int:
    """失效日期没有依据的恢复成长期有效。

    失效日期由版本链（supersedes）和废止条款（abolishes）决定。文件改名、拆开同名法规之后，
    原来的依据没了，旧的失效日期却还留着；这里在关系重建后把它们改回来。1970-01-01 是手工标记，不动。
    """
    explained = Relationship.select(Relationship.target_id).where(
        Relationship.type.in_([Relationship.SUPERSEDES, Relationship.ABOLISHES]))
    count = 0
    for law in Law.select().where(Law.valid_to.not_in([FOREVER, UNKNOWN_EXPIRY]), Law.id.not_in(explained)):
        print(f"↩️ {law} 失效于 {law.valid_to} 没有依据，恢复为长期有效")
        law.valid_to = FOREVER
        law.save()
        count += 1
    return count


def invalidate_laws(db: Database) -> int:
    """正文写明「《某法》同时废止」的，某法最后一个版本在本法生效时失效。案例只是引述，不算。

    新法的后续版本往往保留「《某法》同时废止」，几部法规都写了的，取最早生效的那一部。
    """
    count = 0
    # 被废止的版本 id → (生效日期, 废止它的法规, 被废止的版本)
    earliest: dict = {}
    for law, path in db.resolved_laws():
        if law.level == "案例":
            continue
        content = path.read_text(encoding="utf-8")
        # 国务院的废止决定列名单，其余法规写「《某法》同时废止」
        if "决定" in law.name:
            abolished_names = extract_decision_abolished_names(content) or extract_abolished_law_names(content)
        else:
            abolished_names = extract_abolished_law_names(content)
        valid_from = law.valid_from or law.publish
        if not abolished_names or not valid_from:
            continue
        for name in abolished_names:
            # 同名版本之间的失效衔接由 update_versions 处理，此处只处理跨法律废止
            if name == law.name:
                continue
            versions = sorted(Law.select().where(Law.name == name), key=lambda x: x.publish or "")
            if not versions:
                continue
            last = versions[-1]
            # 仅当该版本在废止生效日期之前已发布时才失效；
            # 否则多为同名但实为另一部法律（如旧《国家安全法》→《反间谍法》）
            if last.publish and last.publish >= valid_from:
                continue
            # 名单里这一项的日期比最新版本早：废止的是库里没有的旧版本（如 1987 年的《广播电视设施保护条例》）
            listed = decision_listed_date(content, name) if "决定" in law.name else None
            if listed and last.publish and last.publish > listed:
                continue
            # 新版已通过版本链（含改名型修正）取代旧版：正文里的「同时废止」可能指向更早的
            # 令号版本（如2009令5号文本保留的是废止2002令15号的条款），不能据此废止当前旧版。
            if Relationship.select().where(
                Relationship.source_id == law.id,
                Relationship.target_id == last.id,
                Relationship.type == Relationship.SUPERSEDES,
            ).exists():
                continue
            if last.id not in earliest or valid_from < earliest[last.id][0]:
                earliest[last.id] = (valid_from, law, last)
    for valid_from, law, last in earliest.values():
        Relationship.relate(law, last, Relationship.ABOLISHES, valid_from)
        # 换令号、全文重写但明文废止且核心名称一致（如「暂行条例」→「条例」）：
        # 同时并入版本链，否则新旧名称不同，同名分组与令号改名规则都接不上。
        if is_rename_replacement(last.name, law.name):
            Relationship.relate(law, last, Relationship.SUPERSEDES, valid_from)
            old_versions = sorted(Law.select().where(Law.name == last.name),
                                  key=lambda x: x.publish or "")
            total = len(old_versions) + 1
            for version in [*old_versions, law]:
                if (version.ver or 1) < total:
                    version.ver = total
                    version.save()
            # 上面重新查询出的对象与扫描时的 last 可能不是同一实例；
            # 同步外层 last，避免随后 valid_to 保存时用旧 ver 覆盖。
            last.ver = total
        if not valid_from:
            continue
        # valid_to 是最后有效日：废止决定施行日的前一天；关系 date 仍记施行日
        last_valid = (date.fromisoformat(valid_from) - timedelta(days=1)).isoformat()
        if last.valid_from and last_valid < last.valid_from:
            print(f"⚠️ {last} 废止施行日 {valid_from} 早于其施行日，未改写 valid_to")
            continue
        if last.valid_to != last_valid:
            last.valid_to = last_valid
            last.save()
            print(f"✅ {last} 因《{law.name}》废止，最后有效日 {last_valid}（{valid_from} 施行）")
            count += 1
    return count


def update_implementations(db: Database):
    """实施条例、司法解释、法律解释指向它实施或解释的法律。

    同名多个版本时取本文件生效时已发布的最新版本，都晚于本文件的取最早的版本。
    民法典这类按编拆开的，名称里写了哪一编就指向那一编，否则指向第一编。
    DLC 还会在本体数据库里找 target，source 只来自自己。
    """
    base_laws, base_categories = db.base_laws()
    categories = {**base_categories, **{c.id: c for c in Category.select()}}
    by_name = defaultdict(list)
    parts = defaultdict(list)
    for law in [*Law.select(), *base_laws]:
        by_name[law.name].append(law)
        category = categories.get(law.category_id)
        if category and law.name.startswith(f"{category.name} "):
            parts[category.name].append(law)
    for laws in by_name.values():
        laws.sort(key=lambda x: x.publish or "")
    for laws in parts.values():
        laws.sort(key=lambda x: x.order if x.order is not None else 1 << 30)

    def version_at(name: str, date: str | None) -> "Law":
        versions = by_name[name]
        published = [v for v in versions if date and v.publish and v.publish <= date]
        return published[-1] if published else versions[0]

    def relate(law: "Law", target: "Law"):
        if target.id != law.id and target.name != law.name:
            Relationship.relate(law, target, Relationship.IMPLEMENTS)

    for law in Law.select().where(Law.level != "案例"):
        date = law.valid_from or law.publish
        for name, rest in extract_implemented_law_names(law.name):
            if name in by_name:
                relate(law, version_at(name, date))
            elif name in parts:
                named = [p for p in parts[name] if rest.startswith(p.name[len(name) + 1:].removesuffix("编"))]
                relate(law, (named or parts[name])[0])

    # 部门规章、行政法规第一条写明的立法依据
    for law, path in db.resolved_laws():
        levels = BASIS_TARGET_LEVELS.get(law.level)
        if not levels:
            continue
        date = law.valid_from or law.publish
        for name in extract_basis_law_names(path.read_text(encoding="utf-8")):
            if name in by_name and by_name[name][-1].level in levels:
                relate(law, version_at(name, date))
            elif name in parts and parts[name][0].level in levels:
                relate(law, parts[name][0])
