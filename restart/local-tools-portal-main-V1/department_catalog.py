from __future__ import annotations


DEPARTMENTS = [
    {
        "id": "sales",
        "name": "营销",
        "summary": "适合客户开发、客户订单、出货、报关、出口单证相关工具。",
    },
    {
        "id": "purchase",
        "name": "采购",
        "summary": "适合供应商、采购计划、发票、对账相关工具。",
    },
    {
        "id": "finance",
        "name": "财务",
        "summary": "适合发票、对账、费用、汇总报表、财务整理相关工具。",
    },
    {
        "id": "data",
        "name": "数据",
        "summary": "适合数据整理、报表分析、批量清洗、导入导出相关工具。",
    },
    {
        "id": "quality",
        "name": "质检",
        "summary": "适合验货、检测、质量跟进相关工具。",
    },
    {
        "id": "design",
        "name": "设计",
        "summary": "适合图稿、唛头、版式、设计资料相关工具。",
    },
    {
        "id": "other",
        "name": "其他",
        "summary": "集中放置暂不属于现有业务部门的通用工具，方便后续持续扩展。",
    },
]

DEPARTMENT_SUBSECTIONS = {}

DEPARTMENT_MAP = {department["id"]: department for department in DEPARTMENTS}
UNASSIGNED_DEPARTMENT = {
    "id": "unassigned",
    "name": "待分类",
    "summary": "这个入口还没有归到具体部门。",
}
UNASSIGNED_SUBSECTION = {
    "id": "",
    "name": "",
    "summary": "",
}


def get_department(department_id: str | None) -> dict[str, str]:
    key = (department_id or "").strip().lower()
    return DEPARTMENT_MAP.get(key, UNASSIGNED_DEPARTMENT)


def get_department_subsections(department_id: str | None) -> list[dict[str, str]]:
    key = (department_id or "").strip().lower()
    return list(DEPARTMENT_SUBSECTIONS.get(key, []))


def get_subsection(department_id: str | None, subsection_id: str | None) -> dict[str, str]:
    key = (department_id or "").strip().lower()
    target = (subsection_id or "").strip().lower()
    if not key or not target:
        return UNASSIGNED_SUBSECTION

    for subsection in DEPARTMENT_SUBSECTIONS.get(key, []):
        if subsection["id"] == target:
            return subsection
    return UNASSIGNED_SUBSECTION
