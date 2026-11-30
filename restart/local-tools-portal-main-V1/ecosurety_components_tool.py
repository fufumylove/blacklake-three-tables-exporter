from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping
from zoneinfo import ZoneInfo


CSV_HEADERS = [
    "Product Key",
    "Component Key",
    "Supplier Name",
    "Is Separated By Hand",
    "Parent Component Key",
    "Packaging Class",
    "Packaging Material",
    "Is Rigid Plastic",
    "Packaging Format",
    "Other Packaging Format",
    "RAM output",
    "RAM reason",
    "RAM source",
    "Is Producer Branded Packaging",
    "Is Producer Packer Filler",
    "Commonly Ends Up In Public Bins",
    "Is Supplied Empty",
    "Is Hired or Loaned",
    "Is Designed To Be Reusable",
    "Is Part of Drinks Container",
    "Weight (g)",
    "Identical Component Count",
    "Volume (ml)",
    "Is Packaging Transparent",
    "Has Carbon Black",
    "Data Collection Methodology",
    "Recycled Content Percentage",
    "Recycled Content Type",
    "Is Medicinal",
    "Is Last Substantial Modification",
    "OPRL",
    "Forestry Certification",
    "Notes",
]

FIXED_SUPPLIER_NAME = "98451 ORIENTGROW DESIGN HOLDING CO L"
DEFAULT_EXPORT_COMPANY = "orientgrow"
DEFAULT_EXPORT_PREFIX = "component"
EXPORT_TIMEZONE = ZoneInfo("Asia/Shanghai")


OWNER_OPTIONS = [
    {"id": "sales", "zh": "营销", "en": "Sales"},
    {"id": "purchase", "zh": "采购", "en": "Purchasing"},
    {"id": "quality", "zh": "质检", "en": "Quality"},
    {"id": "data", "zh": "数据", "en": "Data"},
]

OWNER_MAP = {item["id"]: item for item in OWNER_OPTIONS}

FIELD_GROUPS = [
    {
        "id": "identity",
        "zh": "组件基础信息",
        "en": "Component identity",
        "summary": "对应上传表格第 1-5 列：产品、组件、供应商、手工分离和父级组件。",
    },
    {
        "id": "material",
        "zh": "包装材质与形态",
        "en": "Material and format",
        "summary": "对应上传表格第 6-10 列：包装层级、材料、硬质塑料、形式和 Other 形式。",
    },
    {
        "id": "ram",
        "zh": "RAM 判断",
        "en": "RAM assessment",
        "summary": "对应上传表格第 11-13 列：RAM output、RAM reason 和 RAM source。",
    },
    {
        "id": "regulatory",
        "zh": "法规判断",
        "en": "Regulatory flags",
        "summary": "对应上传表格第 14-20 列：生产者责任、公共垃圾桶、空包装、租借、复用和饮料容器。",
    },
    {
        "id": "measurements",
        "zh": "重量与数量",
        "en": "Measurements",
        "summary": "对应上传表格第 21-23 列：重量、相同组件数量和体积。",
    },
    {
        "id": "recycling",
        "zh": "回收、认证与补充",
        "en": "Recycling, certification and notes",
        "summary": "对应上传表格第 24-33 列：透明/炭黑、数据方法、再生料、药用、OPRL、森林认证和备注。",
    },
]

GROUP_MAP = {item["id"]: item for item in FIELD_GROUPS}


YES_NO_OPTIONS = [
    {"value": "", "zh": "NA : Empty", "en": "Blank"},
    {"value": "Y", "zh": "是（Y）", "en": "Yes"},
    {"value": "N", "zh": "否（N）", "en": "No"},
]


SELECT_OPTIONS = {
    "Packaging Class": [
        "Primary",
        "Secondary",
        "Shipment",
        "Tertiary",
    ],
    "Packaging Material": [
        "Aluminium",
        "Composite - majority aluminium-based",
        "Composite - majority fibre-based",
        "Composite - majority glass-based",
        "Composite - majority plastic-based",
        "Composite - majority steel-based",
        "Glass",
        "Glass - Amber",
        "Glass - Blue",
        "Glass - Flint",
        "Glass - Green",
        "Glass - Other colour",
        "Other - Bagasse",
        "Other - Bamboo",
        "Other - Bio-degradable plastic",
        "Other - Brass",
        "Other - Cast iron",
        "Other - Ceramic",
        "Other - Chalk",
        "Other - Cloth",
        "Other - Copper",
        "Other - Cork",
        "Other - Cotton",
        "Other - Flax-based",
        "Other - Glue",
        "Other - Hessian",
        "Other - Ink",
        "Other - Jute",
        "Other - Magnet",
        "Other - Nitrile",
        "Other - Other",
        "Other - Palm leaf",
        "Other - Potato Starch",
        "Other - Raffia",
        "Other - Rayon",
        "Other - Ribbon",
        "Other - Rubber",
        "Other - Silicone",
        "Other - Silver",
        "Other - String",
        "Other - Textile",
        "Other - Tin",
        "Other - Twine",
        "Other - Vermiculite",
        "Other - Wax",
        "Other - Zamac",
        "Paper",
        "Paper - Cardboard",
        "Paper - Fibre-composite",
        "Paper - Paper",
        "Paper - Starch based",
        "Paper - Sugar-cane based",
        "Plastic",
        "Plastic - Bio-based",
        "Plastic - Biodegradable",
        "Plastic - EPS",
        "Plastic - HDPE",
        "Plastic - LDPE",
        "Plastic - Non fossil fuel derived",
        "Plastic - Other",
        "Plastic - Oxo-degradable",
        "Plastic - Oxy-degradable",
        "Plastic - PA",
        "Plastic - PE",
        "Plastic - PET",
        "Plastic - PP",
        "Plastic - PS",
        "Plastic - PVC",
        "Steel",
        "Wood",
        "Wood - Chipboard",
        "Wood - Hardboard",
        "Wood - MDF",
        "Wood - Particle board, OSB",
        "Wood - Plywood",
        "Wood - Sawn timber",
    ],
    "Packaging Format": [
        "Adhesive",
        "Aerosol can",
        "Applicator and lid",
        "Atomiser",
        "Backing card",
        "Bag",
        "Band",
        "Banding",
        "Barrell",
        "Basket",
        "Beverage Carton",
        "Blister",
        "Bottle & Trigger",
        "Bottle (beverage)",
        "Bottle (non-beverage)",
        "Bottle Cap",
        "Bottle Pump",
        "Bottle seal",
        "Bottle washer",
        "Bowl",
        "Box",
        "Box inner",
        "Box Tape",
        "Box Window",
        "Bracket",
        "Bubble wrap",
        "Bucket",
        "Cable tie",
        "Cage",
        "Cake Board",
        "Can (beverage)",
        "Can (food)",
        "Can (food/beverage)",
        "Can (non-food/beverage)",
        "Can end",
        "Can lid",
        "Cannister",
        "Cap",
        "Capsule",
        "Card",
        "Carton",
        "Carton Board",
        "Carton Non Beverage",
        "Case",
        "Clip",
        "Closure",
        "Collar",
        "Corner protector",
        "Cup",
        "Cushioning",
        "Dish",
        "Divider",
        "Envelope",
        "Film",
        "Flask",
        "Foam",
        "Foil",
        "Foil Bag",
        "Glue",
        "Handle",
        "Hang tag",
        "Hanger",
        "Hanging Bag",
        "Insert",
        "Jar",
        "Jug",
        "Keg",
        "Label",
        "Layer Pad",
        "Lid",
        "Liner",
        "Mats",
        "Net",
        "Net bag",
        "Nozzle",
        "Other - please specify",
        "Other rigid",
        "Packet",
        "Pallet",
        "Pallet wrap",
        "Pillow",
        "Pod",
        "Pot",
        "Pouch",
        "Preform",
        "Pump",
        "Punnet",
        "Ribbon",
        "Sachet",
        "Sack",
        "Seal",
        "Sheet",
        "Shive",
        "Shoe insert",
        "Shrink wrap",
        "Silica gel packet",
        "Sleeve",
        "Staple",
        "Sticker",
        "Strapping",
        "String",
        "Tag",
        "Tape",
        "Tie",
        "Tin",
        "Tissue",
        "Tray",
        "Trigger",
        "Tub",
        "Tube",
        "Vent plug",
        "Vial",
        "Window",
        "Wrap",
    ],
    "RAM output": [
        "Amber",
        "Green",
        "Red",
        "Unknown",
    ],
    "RAM source": [
        "Contractual agreement with suppliers",
        "Other",
        "Packaging database",
        "Specification document",
        "Supplier statement",
    ],
    "Data Collection Methodology": [
        "Calculated Average",
        "Physically weighed",
        "Product specification",
        "Sample average",
    ],
    "Recycled Content Type": [
        "Post-consumer",
        "Pre & Post Consumer Mix",
        "Pre-consumer",
        "Unknown",
    ],
    "OPRL": [
        "Check Home Collections",
        "Do Not Recycle",
        "Recycle",
        "Recycle at coffee shop or recycling point",
        "Recycle at recycling point",
        "Recycle with bags at larger supermarkets",
        "Refill at home",
        "Refill in store",
        "Return to refill",
    ],
    "Forestry Certification": [
        "Recycled - Certified (FSC)",
        "Recycled - Certified (PEFC)",
        "Recycled - Non-certified",
        "Virgin - Certified (FSC)",
        "Virgin - Certified (PEFC)",
        "Virgin - Non-certified",
    ],
}

OPTION_ZH = {
    "Primary": "一级/直接包装",
    "Secondary": "二级包装",
    "Shipment": "运输包装",
    "Tertiary": "三级包装",
    "Aluminium": "铝",
    "Composite - majority aluminium-based": "复合材料 - 以铝为主",
    "Composite - majority fibre-based": "复合材料 - 以纤维为主",
    "Composite - majority glass-based": "复合材料 - 以玻璃为主",
    "Composite - majority plastic-based": "复合材料 - 以塑料为主",
    "Composite - majority steel-based": "复合材料 - 以钢为主",
    "Glass": "玻璃",
    "Glass - Amber": "玻璃 - 琥珀色",
    "Glass - Blue": "玻璃 - 蓝色",
    "Glass - Flint": "玻璃 - 透明",
    "Glass - Green": "玻璃 - 绿色",
    "Glass - Other colour": "玻璃 - 其他颜色",
    "Other - Bagasse": "其他 - 甘蔗渣",
    "Other - Bamboo": "其他 - 竹",
    "Other - Bio-degradable plastic": "其他 - 生物降解塑料",
    "Other - Brass": "其他 - 黄铜",
    "Other - Cast iron": "其他 - 铸铁",
    "Other - Ceramic": "其他 - 陶瓷",
    "Other - Chalk": "其他 - 粉笔/白垩",
    "Other - Cloth": "其他 - 布",
    "Other - Copper": "其他 - 铜",
    "Other - Cork": "其他 - 软木",
    "Other - Cotton": "其他 - 棉",
    "Other - Flax-based": "其他 - 亚麻基",
    "Other - Glue": "其他 - 胶水",
    "Other - Hessian": "其他 - 麻布",
    "Other - Ink": "其他 - 油墨",
    "Other - Jute": "其他 - 黄麻",
    "Other - Magnet": "其他 - 磁铁",
    "Other - Nitrile": "其他 - 丁腈",
    "Other - Other": "其他 - 其他",
    "Other - Palm leaf": "其他 - 棕榈叶",
    "Other - Potato Starch": "其他 - 马铃薯淀粉",
    "Other - Raffia": "其他 - 酒椰纤维",
    "Other - Rayon": "其他 - 人造丝",
    "Other - Ribbon": "其他 - 丝带",
    "Other - Rubber": "其他 - 橡胶",
    "Other - Silicone": "其他 - 硅胶",
    "Other - Silver": "其他 - 银",
    "Other - String": "其他 - 绳",
    "Other - Textile": "其他 - 纺织物",
    "Other - Tin": "其他 - 锡",
    "Other - Twine": "其他 - 麻绳",
    "Other - Vermiculite": "其他 - 蛭石",
    "Other - Wax": "其他 - 蜡",
    "Other - Zamac": "其他 - 锌铝合金",
    "Paper": "纸",
    "Paper - Cardboard": "纸 - 纸板",
    "Paper - Fibre-composite": "纸 - 纤维复合",
    "Paper - Paper": "纸 - 纸",
    "Paper - Starch based": "纸 - 淀粉基",
    "Paper - Sugar-cane based": "纸 - 甘蔗基",
    "Plastic": "塑料",
    "Plastic - Bio-based": "塑料 - 生物基",
    "Plastic - Biodegradable": "塑料 - 可生物降解",
    "Plastic - EPS": "塑料 - EPS",
    "Plastic - HDPE": "塑料 - HDPE",
    "Plastic - LDPE": "塑料 - LDPE",
    "Plastic - Non fossil fuel derived": "塑料 - 非化石来源",
    "Plastic - Other": "塑料 - 其他",
    "Plastic - Oxo-degradable": "塑料 - 氧化降解",
    "Plastic - Oxy-degradable": "塑料 - 氧降解",
    "Plastic - PA": "塑料 - PA",
    "Plastic - PE": "塑料 - PE",
    "Plastic - PET": "塑料 - PET",
    "Plastic - PP": "塑料 - PP",
    "Plastic - PS": "塑料 - PS",
    "Plastic - PVC": "塑料 - PVC",
    "Steel": "钢",
    "Wood": "木材",
    "Wood - Chipboard": "木材 - 刨花板",
    "Wood - Hardboard": "木材 - 硬质纤维板",
    "Wood - MDF": "木材 - 中密度纤维板",
    "Wood - Particle board, OSB": "木材 - 刨花板/OSB",
    "Wood - Plywood": "木材 - 胶合板",
    "Wood - Sawn timber": "木材 - 锯材",
    "Adhesive": "胶粘剂",
    "Aerosol can": "气雾罐",
    "Applicator and lid": "涂抹器和盖子",
    "Atomiser": "雾化器",
    "Backing card": "背卡",
    "Bag": "袋",
    "Band": "带",
    "Banding": "捆扎带",
    "Barrell": "桶",
    "Basket": "篮",
    "Beverage Carton": "饮料纸盒",
    "Blister": "吸塑泡罩",
    "Bottle & Trigger": "瓶和喷头",
    "Bottle (beverage)": "瓶（饮料）",
    "Bottle (non-beverage)": "瓶（非饮料）",
    "Bottle Cap": "瓶盖",
    "Bottle Pump": "瓶泵",
    "Bottle seal": "瓶封",
    "Bottle washer": "瓶垫圈",
    "Bowl": "碗",
    "Box": "盒/箱",
    "Box inner": "盒内衬",
    "Box Tape": "箱胶带",
    "Box Window": "盒窗",
    "Bracket": "支架",
    "Bubble wrap": "气泡膜",
    "Bucket": "桶",
    "Cable tie": "扎带",
    "Cage": "笼/框",
    "Cake Board": "蛋糕托板",
    "Can (beverage)": "罐（饮料）",
    "Can (food)": "罐（食品）",
    "Can (food/beverage)": "罐（食品/饮料）",
    "Can (non-food/beverage)": "罐（非食品/饮料）",
    "Can end": "罐端",
    "Can lid": "罐盖",
    "Cannister": "罐筒",
    "Cap": "盖",
    "Capsule": "胶囊/小盖",
    "Card": "卡片",
    "Carton": "纸盒",
    "Carton Board": "纸盒板",
    "Carton Non Beverage": "非饮料纸盒",
    "Case": "外箱/盒",
    "Clip": "夹",
    "Closure": "封口件",
    "Collar": "套环",
    "Corner protector": "护角",
    "Cup": "杯",
    "Cushioning": "缓冲件",
    "Dish": "盘",
    "Divider": "隔板",
    "Envelope": "信封/封套",
    "Film": "薄膜",
    "Flask": "瓶/烧瓶",
    "Foam": "泡沫",
    "Foil": "箔",
    "Foil Bag": "箔袋",
    "Glue": "胶水",
    "Handle": "手柄",
    "Hang tag": "吊牌",
    "Hanger": "挂钩/衣架",
    "Hanging Bag": "挂袋",
    "Insert": "内托/插页",
    "Jar": "罐",
    "Jug": "壶",
    "Keg": "小桶",
    "Label": "标签",
    "Layer Pad": "层垫",
    "Lid": "盖子",
    "Liner": "内衬",
    "Mats": "垫",
    "Net": "网",
    "Net bag": "网袋",
    "Nozzle": "喷嘴",
    "Other - please specify": "其他 - 请说明",
    "Other rigid": "其他硬质件",
    "Packet": "小包",
    "Pallet": "托盘",
    "Pallet wrap": "托盘缠绕膜",
    "Pillow": "枕包",
    "Pod": "胶囊包",
    "Pot": "罐/杯",
    "Pouch": "袋/软包",
    "Preform": "瓶胚",
    "Pump": "泵",
    "Punnet": "水果盒/小篮盒",
    "Ribbon": "丝带",
    "Sachet": "小袋",
    "Sack": "大袋",
    "Seal": "封条/密封件",
    "Sheet": "片材",
    "Shive": "薄片/垫片",
    "Shoe insert": "鞋撑/鞋内衬",
    "Shrink wrap": "热缩膜",
    "Silica gel packet": "干燥剂包",
    "Sleeve": "套",
    "Staple": "订书钉",
    "Sticker": "贴纸",
    "Strapping": "打包带",
    "String": "绳",
    "Tag": "吊牌",
    "Tape": "胶带",
    "Tie": "扎带/绑带",
    "Tin": "锡罐",
    "Tissue": "薄纸",
    "Tray": "托盘/托盒",
    "Trigger": "喷头",
    "Tub": "桶/盆",
    "Tube": "管",
    "Vent plug": "通气塞",
    "Vial": "小瓶",
    "Window": "窗口",
    "Wrap": "包裹膜",
    "Amber": "琥珀/橙色",
    "Green": "绿色",
    "Red": "红色",
    "Unknown": "未知",
    "Calculated Average": "计算平均值",
    "Physically weighed": "实际称重",
    "Product specification": "产品规格书",
    "Sample average": "样品平均值",
    "Post-consumer": "消费后回收料",
    "Pre & Post Consumer Mix": "消费前后混合回收料",
    "Pre-consumer": "消费前回收料",
    "Check Home Collections": "查看家庭回收要求",
    "Do Not Recycle": "不可回收",
    "Recycle": "可回收",
    "Recycle at coffee shop or recycling point": "咖啡店或回收点回收",
    "Recycle at recycling point": "回收点回收",
    "Recycle with bags at larger supermarkets": "大型超市袋装回收",
    "Refill at home": "在家补充",
    "Refill in store": "店内补充",
    "Return to refill": "返回补充",
    "Recycled - Certified (FSC)": "回收料 - FSC 认证",
    "Recycled - Certified (PEFC)": "回收料 - PEFC 认证",
    "Recycled - Non-certified": "回收料 - 未认证",
    "Virgin - Certified (FSC)": "原生料 - FSC 认证",
    "Virgin - Certified (PEFC)": "原生料 - PEFC 认证",
    "Virgin - Non-certified": "原生料 - 未认证",
    "Contractual agreement with suppliers": "与供应商的合同协议",
    "Other": "其他",
    "Packaging database": "包装数据库",
    "Specification document": "规格文件",
    "Supplier statement": "供应商声明",
}


@dataclass(frozen=True)
class EcosuretyField:
    header: str
    slug: str
    zh: str
    en: str
    kind: str
    group: str
    owner: str
    required: bool = False
    placeholder: str = ""
    help_text: str = ""
    default_value: str = ""
    locked_value: str = ""
    read_only: bool = False
    yes_title: str = ""
    yes_hint: str = ""
    no_title: str = ""
    no_hint: str = ""

    @property
    def owner_label(self) -> str:
        owner = OWNER_MAP.get(self.owner, {"zh": "待分配", "en": "Unassigned"})
        return f"{owner['zh']} / {owner['en']}"

    @property
    def group_label(self) -> str:
        group = GROUP_MAP.get(self.group, {"zh": "", "en": ""})
        return f"{group['zh']} / {group['en']}".strip(" /")

    @property
    def options(self) -> list[dict[str, str]]:
        if self.kind == "yes_no":
            return list(YES_NO_OPTIONS)
        values = SELECT_OPTIONS.get(self.header, [])
        return [{"value": "", "zh": "NA : Empty", "en": "Blank"}] + [
            {"value": value, "zh": OPTION_ZH.get(value, value), "en": value}
            for value in values
        ]


FIELDS = [
    EcosuretyField("Product Key", "product_key", "产品编号", "Product Key", "text", "identity", "sales", True, "例如：7186446"),
    EcosuretyField(
        "Component Key",
        "component_key",
        "组件 Key",
        "Component Key",
        "text",
        "identity",
        "sales",
        True,
        "例如：7186446 Swing tag",
        "填写格式：keycode + 包装部件名，例如 7186446 Swing tag。",
    ),
    EcosuretyField(
        "Supplier Name",
        "supplier_name",
        "供应商",
        "Supplier Name",
        "text",
        "identity",
        "sales",
        True,
        FIXED_SUPPLIER_NAME,
        "固定供应商。导出 CSV 会强制写入这个值。",
        FIXED_SUPPLIER_NAME,
        FIXED_SUPPLIER_NAME,
    ),
    EcosuretyField(
        "Is Separated By Hand",
        "is_separated_by_hand",
        "是否能手工分离",
        "Is Separated By Hand",
        "yes_no",
        "identity",
        "quality",
        True,
        help_text="判断该包装部件是否可以用手从其他组件上轻松分开；能分开选“能手工分离”，不能轻松分开选“不能手工分离”。导出时写入 Y 或 N。",
        yes_title="能手工分离",
        yes_hint="可以用手从其他组件上轻松分开；导出 Y",
        no_title="不能手工分离",
        no_hint="不能轻松分开，或分开会损坏/撕裂；导出 N",
    ),
    EcosuretyField(
        "Parent Component Key",
        "parent_component_key",
        "父级组件 Key",
        "Parent Component Key",
        "text",
        "identity",
        "sales",
        True,
        "例如：7186446 Swing tag",
        "填这个组件所属的父级 Component Key；如果 Ecosurety 要求指向自身，就填写同一个 Component Key。",
    ),
    EcosuretyField("Packaging Class", "packaging_class", "包装层级", "Packaging Class", "select", "material", "sales", True, help_text="按 Ecosurety 下拉选项选择：Primary、Secondary、Shipment、Tertiary。"),
    EcosuretyField("Packaging Material", "packaging_material", "包装材料", "Packaging Material", "select", "material", "purchase", True, help_text="按材料选择；页面显示中文说明，导出仍使用 Ecosurety 英文选项值。"),
    EcosuretyField(
        "Is Rigid Plastic",
        "is_rigid_plastic",
        "是否硬质塑料",
        "Is Rigid Plastic",
        "yes_no",
        "material",
        "quality",
        True,
        help_text="判断该包装部件是否属于硬质塑料；导出时写入 Y 或 N。",
        yes_title="是硬质塑料",
        yes_hint="硬质塑料盒、硬质盖等；导出 Y",
        no_title="不是硬质塑料",
        no_hint="纸、玻璃、金属、软膜等；导出 N",
    ),
    EcosuretyField("Packaging Format", "packaging_format", "包装形式", "Packaging Format", "select", "material", "sales", True, help_text="按 Ecosurety 的包装形式下拉选项选择；导出保留英文原值。"),
    EcosuretyField(
        "Other Packaging Format",
        "other_packaging_format",
        "其他包装形式",
        "Other Packaging Format",
        "text",
        "material",
        "sales",
        placeholder="无需填写",
        help_text="当前流程不用填写这一列；导出保持空白。",
        read_only=True,
    ),
    EcosuretyField("RAM output", "ram_output", "RAM 输出", "RAM output", "select", "ram", "data", True, help_text="按 Ecosurety 选项选择 Amber、Green、Red 或 Unknown。"),
    EcosuretyField("RAM reason", "ram_reason", "RAM 原因", "RAM reason", "text", "ram", "data", True, "例如：Paper", "填写 RAM 判断原因；导出会原样写入 RAM reason 列。"),
    EcosuretyField("RAM source", "ram_source", "RAM 来源", "RAM source", "select", "ram", "data", True, help_text="按 Ecosurety 下拉选项选择 RAM 来源。"),
    EcosuretyField(
        "Is Producer Branded Packaging",
        "is_producer_branded_packaging",
        "是否生产者品牌包装",
        "Is Producer Branded Packaging",
        "yes_no",
        "regulatory",
        "sales",
        True,
        help_text="判断包装上是否带有生产者/品牌方相关品牌信息；导出时写入 Y 或 N。",
        yes_title="是品牌包装",
        yes_hint="带有品牌/生产者识别信息；导出 Y",
        no_title="不是品牌包装",
        no_hint="没有品牌/生产者识别信息；导出 N",
    ),
    EcosuretyField(
        "Is Producer Packer Filler",
        "is_producer_packer_filler",
        "是否生产者/包装/灌装方",
        "Is Producer Packer Filler",
        "yes_no",
        "regulatory",
        "sales",
        True,
        help_text="判断我们是否属于该包装的生产者、包装方或灌装方；导出时写入 Y 或 N。",
        yes_title="是生产/包装/灌装方",
        yes_hint="我们承担该角色；导出 Y",
        no_title="不是该角色",
        no_hint="我们不承担该角色；导出 N",
    ),
    EcosuretyField(
        "Commonly Ends Up In Public Bins",
        "commonly_ends_up_in_public_bins",
        "是否通常进入公共垃圾桶",
        "Commonly Ends Up In Public Bins",
        "yes_no",
        "regulatory",
        "quality",
        True,
        help_text="判断该包装是否通常会被消费者丢进公共垃圾桶；导出时写入 Y 或 N。",
        yes_title="通常会进公共垃圾桶",
        yes_hint="常见于户外/公共场景丢弃；导出 Y",
        no_title="通常不会",
        no_hint="一般不会进入公共垃圾桶；导出 N",
    ),
    EcosuretyField(
        "Is Supplied Empty",
        "is_supplied_empty",
        "是否空包装供应",
        "Is Supplied Empty",
        "yes_no",
        "regulatory",
        "sales",
        True,
        help_text="判断该包装是否以空包装形式供应；导出时写入 Y 或 N。",
        yes_title="空包装供应",
        yes_hint="供应时包装内没有产品；导出 Y",
        no_title="不是空包装供应",
        no_hint="供应时已装有产品或不适用；导出 N",
    ),
    EcosuretyField(
        "Is Hired or Loaned",
        "is_hired_or_loaned",
        "是否租借/借出",
        "Is Hired or Loaned",
        "yes_no",
        "regulatory",
        "sales",
        True,
        help_text="判断该包装是否属于租借或借出使用；导出时写入 Y 或 N。",
        yes_title="租借/借出",
        yes_hint="包装以租借或借出方式使用；导出 Y",
        no_title="不是租借/借出",
        no_hint="常规销售/一次性供应；导出 N",
    ),
    EcosuretyField(
        "Is Designed To Be Reusable",
        "is_designed_to_be_reusable",
        "是否设计为可重复使用",
        "Is Designed To Be Reusable",
        "yes_no",
        "regulatory",
        "quality",
        True,
        help_text="判断该包装是否设计为可多次重复使用；导出时写入 Y 或 N。",
        yes_title="设计为可重复使用",
        yes_hint="结构/用途支持多次重复使用；导出 Y",
        no_title="不是重复使用设计",
        no_hint="一次性或非重复使用设计；导出 N",
    ),
    EcosuretyField(
        "Is Part of Drinks Container",
        "is_part_of_drinks_container",
        "是否饮料容器一部分",
        "Is Part of Drinks Container",
        "yes_no",
        "regulatory",
        "quality",
        True,
        help_text="判断该部件是否属于饮料容器的一部分；导出时写入 Y 或 N。",
        yes_title="属于饮料容器",
        yes_hint="是饮料瓶/罐/纸盒等容器的一部分；导出 Y",
        no_title="不属于饮料容器",
        no_hint="不是饮料容器部件；导出 N",
    ),
    EcosuretyField("Weight (g)", "weight_g", "重量（克）", "Weight (g)", "number", "measurements", "purchase", True, "例如：12.5", "填写该包装部件单个重量，单位为 g。"),
    EcosuretyField("Identical Component Count", "identical_component_count", "相同组件数量", "Identical Component Count", "number", "measurements", "purchase", True, "例如：1", "填写同一个产品中完全相同的该包装部件数量。"),
    EcosuretyField("Volume (ml)", "volume_ml", "体积（毫升）", "Volume (ml)", "number", "measurements", "purchase", True, "例如：500", "如该包装部件需要体积信息，填写 ml；不适用时可留空。"),
    EcosuretyField(
        "Is Packaging Transparent",
        "is_packaging_transparent",
        "包装是否透明",
        "Is Packaging Transparent",
        "yes_no",
        "recycling",
        "quality",
        help_text="判断该包装是否透明；导出时写入 Y 或 N。",
        yes_title="透明",
        yes_hint="包装可透视内容物；导出 Y",
        no_title="不透明",
        no_hint="包装不可透视内容物；导出 N",
    ),
    EcosuretyField(
        "Has Carbon Black",
        "has_carbon_black",
        "是否含炭黑",
        "Has Carbon Black",
        "yes_no",
        "recycling",
        "quality",
        help_text="判断包装材料是否含 carbon black；导出时写入 Y 或 N。",
        yes_title="含炭黑",
        yes_hint="材料含 carbon black；导出 Y",
        no_title="不含炭黑",
        no_hint="材料不含 carbon black；导出 N",
    ),
    EcosuretyField("Data Collection Methodology", "data_collection_methodology", "数据收集方法", "Data Collection Methodology", "select", "recycling", "data", True, help_text="选择数据来源/测量方法，导出值必须匹配 Ecosurety 选项。"),
    EcosuretyField("Recycled Content Percentage", "recycled_content_percentage", "再生料含量百分比", "Recycled Content Percentage", "number", "recycling", "purchase", False, "0-100", "填写再生料百分比，例如 30；没有数据可留空。"),
    EcosuretyField("Recycled Content Type", "recycled_content_type", "再生料类型", "Recycled Content Type", "select", "recycling", "quality", help_text="选择再生料来源类型，导出值必须匹配 Ecosurety 选项。"),
    EcosuretyField(
        "Is Medicinal",
        "is_medicinal",
        "是否药用",
        "Is Medicinal",
        "yes_no",
        "recycling",
        "quality",
        help_text="判断该包装是否用于药品/医疗用途；导出时写入 Y 或 N。",
        yes_title="药用/医疗用途",
        yes_hint="用于药品或医疗相关产品；导出 Y",
        no_title="非药用",
        no_hint="不是药品或医疗用途；导出 N",
    ),
    EcosuretyField(
        "Is Last Substantial Modification",
        "is_last_substantial_modification",
        "是否最后实质性改造",
        "Is Last Substantial Modification",
        "yes_no",
        "recycling",
        "data",
        help_text="判断该环节是否为包装的最后实质性改造；导出时写入 Y 或 N。",
        yes_title="是最后实质性改造",
        yes_hint="该环节完成最后实质性改造；导出 Y",
        no_title="不是最后实质性改造",
        no_hint="该环节不是最后实质性改造；导出 N",
    ),
    EcosuretyField("OPRL", "oprl", "OPRL 回收标识", "OPRL", "select", "recycling", "quality", help_text="选择包装上的 OPRL 回收指引。"),
    EcosuretyField("Forestry Certification", "forestry_certification", "森林认证", "Forestry Certification", "select", "recycling", "quality", help_text="选择纸/木相关材料的森林认证或回收认证状态。"),
    EcosuretyField("Notes", "notes", "备注", "Notes", "textarea", "recycling", "sales", False, "补充说明", "可填写给审核或后续上传时参考的备注。"),
]

FIELD_BY_HEADER = {field.header: field for field in FIELDS}
FIELD_BY_SLUG = {field.slug: field for field in FIELDS}


def _field_initial_value(field: EcosuretyField) -> str:
    return field.locked_value or field.default_value


def blank_row() -> dict[str, str]:
    return {
        header: _field_initial_value(FIELD_BY_HEADER[header])
        for header in CSV_HEADERS
    }


def _clean_text(value: object) -> str:
    if value is None:
        return ""
    return str(value).replace("\r\n", "\n").replace("\r", "\n").strip()


def _header_key(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _decode_csv_bytes(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def normalize_field_value(field: EcosuretyField, value: object) -> str:
    if field.locked_value or field.read_only:
        return field.locked_value or field.default_value
    text = _clean_text(value)
    if field.kind == "yes_no":
        normalized = text.upper()
        if normalized in {"Y", "YES", "TRUE", "1", "是"}:
            return "Y"
        if normalized in {"N", "NO", "FALSE", "0", "否"}:
            return "N"
        return ""
    return text or field.default_value


def normalize_row(raw_row: Mapping[str, object]) -> dict[str, str]:
    row = blank_row()
    for header in CSV_HEADERS:
        field = FIELD_BY_HEADER[header]
        row[header] = normalize_field_value(
            field,
            raw_row.get(header, _field_initial_value(field)),
        )
    return row


def row_has_values(row: Mapping[str, object]) -> bool:
    return any(
        _clean_text(row.get(field.header, ""))
        for field in FIELDS
        if not field.locked_value and not field.read_only
    )


def parse_csv_upload(file_storage) -> tuple[list[dict[str, str]], list[str]]:
    filename = getattr(file_storage, "filename", "") or ""
    data = file_storage.read()
    if not data:
        raise ValueError("CSV 文件是空的。")

    text = _decode_csv_bytes(data)
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("没有读取到 CSV 表头。")

    source_headers = list(reader.fieldnames)
    source_lookup = {_header_key(header): header for header in source_headers}
    missing_headers = [
        header for header in CSV_HEADERS
        if _header_key(header) not in source_lookup
    ]
    extra_headers = [
        header for header in source_headers
        if _header_key(header) not in {_header_key(expected) for expected in CSV_HEADERS}
    ]

    rows: list[dict[str, str]] = []
    for raw_row in reader:
        mapped = {
            expected: raw_row.get(source_lookup.get(_header_key(expected), ""), "")
            for expected in CSV_HEADERS
        }
        row = normalize_row(mapped)
        if row_has_values(row):
            rows.append(row)

    warnings: list[str] = []
    if missing_headers:
        warnings.append("导入文件缺少这些列，页面已按空值补上：" + "、".join(missing_headers))
    if extra_headers:
        warnings.append("导入文件里有额外列，导出时会忽略：" + "、".join(extra_headers[:8]))
    if not rows:
        warnings.append("没有读取到有效组件行，页面已保留一行空白模板。")
    if filename:
        warnings.append(f"已读取来源文件：{filename}")
    return rows, warnings


def rows_from_form(form) -> list[dict[str, str]]:
    field_values = {field.slug: list(form.getlist(field.slug)) for field in FIELDS}
    row_count = max((len(values) for values in field_values.values()), default=0)
    rows: list[dict[str, str]] = []
    for index in range(row_count):
        row = blank_row()
        for field in FIELDS:
            values = field_values.get(field.slug, [])
            value = values[index] if index < len(values) else ""
            row[field.header] = normalize_field_value(field, value)
        if row_has_values(row):
            rows.append(row)
    return rows


def csv_bytes_for_rows(rows: list[dict[str, str]]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=CSV_HEADERS, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(normalize_row(row))
    return buffer.getvalue().encode("utf-8")


def csv_template_bytes() -> bytes:
    return csv_bytes_for_rows([blank_row()])


def default_export_filename() -> str:
    timestamp = datetime.now(EXPORT_TIMEZONE).strftime("%Y%m%d%H%M")
    return f"{DEFAULT_EXPORT_PREFIX}-{DEFAULT_EXPORT_COMPANY}-{timestamp}.csv"


def export_filename(raw_name: object = "") -> str:
    name = _clean_text(raw_name) or default_export_filename()
    if not name.lower().endswith(".csv"):
        name += ".csv"
    safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip(" ._")
    return safe or default_export_filename()


def required_missing_count(rows: list[dict[str, str]]) -> int:
    required_headers = [field.header for field in FIELDS if field.required]
    return sum(
        1
        for row in rows
        for header in required_headers
        if not _clean_text(row.get(header, ""))
    )


def _field_to_view(field: EcosuretyField) -> dict[str, object]:
    return {
        "header": field.header,
        "slug": field.slug,
        "zh": field.zh,
        "en": field.en,
        "kind": field.kind,
        "group": field.group,
        "group_label": field.group_label,
        "owner": field.owner,
        "owner_label": field.owner_label,
        "required": field.required,
        "placeholder": field.placeholder,
        "help_text": field.help_text,
        "default_value": field.default_value,
        "locked_value": field.locked_value,
        "readonly": field.read_only or bool(field.locked_value),
        "choice_ui": bool(field.yes_title and field.no_title),
        "yes_title": field.yes_title,
        "yes_hint": field.yes_hint,
        "no_title": field.no_title,
        "no_hint": field.no_hint,
        "options": field.options,
    }


def build_view_model(
    rows: list[dict[str, str]] | None = None,
    *,
    warnings: list[str] | None = None,
    source_name: str = "",
) -> dict[str, object]:
    normalized_rows = [normalize_row(row) for row in (rows or []) if row_has_values(row)]
    if not normalized_rows:
        normalized_rows = [blank_row()]

    fields = [_field_to_view(field) for field in FIELDS]
    grouped_fields = []
    for group in FIELD_GROUPS:
        group_fields = [field for field in fields if field["group"] == group["id"]]
        grouped_fields.append({**group, "fields": group_fields})

    filled_cells = sum(
        1
        for row in normalized_rows
        for header in CSV_HEADERS
        if _clean_text(row.get(header, ""))
    )
    missing_required = required_missing_count(normalized_rows)
    return {
        "headers": list(CSV_HEADERS),
        "fields": fields,
        "field_groups": grouped_fields,
        "owners": list(OWNER_OPTIONS),
        "rows": normalized_rows,
        "source_name": source_name,
        "default_export_filename": default_export_filename(),
        "warnings": list(warnings or []),
        "stats": {
            "row_count": len(normalized_rows),
            "field_count": len(FIELDS),
            "header_count": len(CSV_HEADERS),
            "filled_cells": filled_cells,
            "missing_required": missing_required,
        },
    }
