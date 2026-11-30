# MiniMax Checklist 与 Specification 文件写作指南

这份文件给之后接入的 MiniMax agent 使用。目标不是写一份“看起来正确”的说明，而是让 agent 生成的新 `Checklist` 和 `GM Product Specification` 文件，在结构、字段、语气、单元格内容和业务取舍上尽量接近本文件夹中的历史文件。

## 1. 适用范围

本目录中的样本主要是 Kmart / Anko 相关的产品签样、样品预评估和 GM Product Specification 文件，格式都是 `.xlsx`。

现有文件大致分两类：

- `Checklist`：24 份左右，单 sheet，sheet 名多为 `Storage unit`，用于 Vendor Sample & Document Pre-assess Checklist。
- `GM PRODUCT SPECIFICTION FORM`：12 份左右，通常包含 `Main Page` 和 `Chemicals` 两个 sheet，用于 General Merchandise Product Specification。

产品类型主要包括：

- 饭盒、便当盒、保鲜盒、塑料/玻璃水杯。
- 保温杯、不锈钢杯、吸管杯、运动瓶。
- 午餐包、冷藏包、top loader、case & bottle set。

MiniMax agent 收到新任务时，必须先判断用户要的是哪一类文件：

- 如果用户说 `checklist`、`checkinglist`、`签样检查表`、`sample checklist`，按 Checklist 规则生成。
- 如果用户说 `specification`、`spec`、`规格书`、`GM PRODUCT SPECIFICTION FORM`，按 Specification 规则生成。
- 如果用户要一套文件，通常需要同时生成 Checklist 和 Specification，并保证 keycode、description、factory、尺寸、重量、材料、测试状态互相一致。

## 2. 总体生成原则

### 2.1 首选复制相近模板

不要从空白 Excel 重新画表。最稳妥的方式是：

1. 在本目录中找同类产品的旧文件。
2. 复制最相近的一份作为模板。
3. 只替换产品相关字段、测量数据、材料、测试状态、图片和日期。
4. 保留 sheet 名、合并单元格、边框、行高、列宽、字体、公式、下拉选项、图片锚点。

模板选择优先级：

1. 同 key product type，例如 bottle 用 bottle，lunch bag 用 lunch bag。
2. 同 factory 或同 supplier。
3. 同材质结构，例如 stainless bottle、plastic bento box、textile cold box。
4. 同文件版本，例如 Checklist `V1` / `V1.04`，Specification `Version 8.2`。

### 2.2 不要过度改写固定模板文案

这些文件是内部业务模板，不是营销文案。很多固定英文标签和拼写沿用了模板原样，包括一些不标准拼写。生成时要保留原风格，例如：

- `SPECIFICTION` 这个文件名拼写在旧文件中大量存在，不要自动改成 `SPECIFICATION`，除非用户明确要求。
- Checklist 中常见 `Apperance`、`volumn`、`polyestyrene`、`muti-layer`、`assessible` 等原模板拼写，不要主动纠正。
- 固定问题句、合规条款、声明段落不要重新润色。

### 2.3 缺数据时宁可留空、Pending 或 N/A

不能编造 APN、HS Code、测试报告、材料、重量、尺寸、工厂名、图片、签名。

处理未知信息的优先级：

- 不适用：填 `N/A`。
- 适用但还没完成：填 `Pending`。
- 结果已确认符合：填 `Meet`。
- 结果已确认不符合：填 `Not Meet`，并在 Remark 写清楚问题和是否下一轮可改善。
- 规格书中的基础事实如果没有来源，优先留空或列为待确认，不要用相近产品猜一个值。

### 2.4 英文风格要像内部 QA 文件

这些文件的语言特征：

- 单元格里多用短语，不写完整长段解释。
- 产品描述、颜色、测试名常用英文大写或首字母大写。
- 尺寸、重量、容量写在同一个短句里，例如 `9.7*9.1*25.1cm,0.429kg,960ml`。
- 材料用逗号或加号串联，例如 `PP, Silicone, Stainless Steel`、`Polyester+PVC`。
- 工艺用名词串联，例如 `Cutting, sewing, inspection, packaging, needle inspection`。
- 结果字段只用模板允许值，不写 `Passed`、`OK`、`Fail`、`Done` 代替。

## 3. 文件命名规则

### 3.1 Checklist 命名

历史文件常见命名：

```text
Checklist format - <keycode>-<DESCRIPTION>.xlsx
Checklist format - <keycode>-<DESCRIPTION>-<中文品名> -签样.xlsx
Checklist-V1.04- <keycode> <DESCRIPTION>.xlsx
<keycode>-<DESCRIPTION>-Checklist format - V1.xlsx
```

规则：

- keycode 放在文件名显眼位置。
- description 尽量使用买手或系统里的英文品名，通常大写。
- 如果源文件夹已有中文品名或用户要求签样，可以保留 `-签样`。
- 不要为了统一命名而破坏用户原始给出的命名习惯。

### 3.2 Specification 命名

历史文件常见命名：

```text
<DESCRIPTION>-GM PRODUCT SPECIFICTION FORM Version 8.2 - <date> - Home.xlsx
GM PRODUCT SPECIFICTION FORM Version 8.2 -Final（<keycode>#）.xlsx
<中文/品牌前缀>GM PRODUCT SPECIFICTION FORM Version 8.2 -Final（<keycode>#）.xlsx
```

规则：

- 保留 `GM PRODUCT SPECIFICTION FORM Version 8.2` 的历史写法。
- 如果是一版最终规格书，用 `Final（<keycode>#）` 风格。
- 如果用户给了日期，用源日期；不要自动用今天日期。

## 4. Checklist 文件写法

### 4.1 Workbook 结构

Checklist 通常只有一个 sheet：

```text
Storage unit
```

典型尺寸：

- 27 或 28 行。
- A 到 M 共 13 列。
- 有 1 张图片，通常是模板自带标识或 logo，保留即可。
- 主要合并区域集中在标题、说明行、section 标题和两轮样品表头。

### 4.2 顶部信息区

顶端 1 到 3 行是文件身份信息。

固定风格：

```text
Vendor Sample & Document Pre-assess Checklist
Modified by:
Approved by:
V1
Manufactory
Vendor
ORIENTGROW DESIGN HOLDING COMPANY LTD
Item No
Description
1st Cons Date
Inspector
```

应填写字段：

| 位置 | 内容 | 写法 |
|---|---|---|
| F1 | Version | 通常 `V1` |
| H1/I1 右侧 | Manufactory | 工厂英文名，按来源原文，不随意统一大小写 |
| K1/M1 右侧 | Vendor | 通常 `ORIENTGROW DESIGN HOLDING COMPANY LTD` |
| H2 | Item No | keycode，纯数字文本 |
| K2/M2 | Description | 英文品名，尽量大写 |
| H3/I3 | 1st Cons Date | 第一次样品确认或 cons 日期 |
| K3/M3 | Inspector | 检查员，例如 `V001092`、`Linda` |

备注行固定保留：

```text
Remark: For any Do Not Meet detected by Vendor QA, please list it in the checklist and add remark in the next column if could improve it in the next round of sample.
```

### 4.3 表头结构

Checklist 的列含义固定：

| 列 | 含义 |
|---|---|
| A | No. |
| B | Reference |
| C | Inspection item |
| D | Requirement |
| E | QA sample stage |
| F | Seal sample stage |
| G | Inspection type |
| H | QA sample stage - Measurements |
| I | QA sample stage - Inspection result |
| J | QA sample stage - Remark |
| K | Seal sample stage - Measurements |
| L | Seal sample stage - Inspection result |
| M | Seal sample stage - Remark |

结果列 I、L 使用下拉值：

```text
Meet
Not Meet
Pending
N/A
```

不要写其他状态。

### 4.4 固定章节和行项目

Checklist 固定分三段：

```text
Sample
Documentation
Package
```

#### Sample 段

常见检查项：

| No. | Reference | Inspection item | Requirement 写法 | Inspection type |
|---|---|---|---|---|
| 1* | Buying brief/buyer sample | Apperance (including colour, shape, coating type, etc | Checking against previous sample and requirement from buying team | Visual check |
| 2* | Buying brief/buyer sample | Key Measurement (including size, weight, volumn, etc.) | Weight / size / capacity | Direct measurement |
| 3* | Buying brief/buyer sample | Component material | 材料清单，或 `.` | Visual check / Inspection |
| 4* | Buying brief/buyer sample | Workmanship | 工艺流程短语 | Visual inspection |
| 5* | Buying brief/buyer sample | sharp points and/or edges, small parts | Shall not have accessible sharp edges and or points. Shall not have accessible loose small part. | Visual check |
| 6 | Buying brief/buyer sample | Moisture content | N/A | Inspection |
| 7 | 测试协议或 buyer sample | Assessment if applicable / Product specification | 适用测试或产品尺寸容量 | Inspection / Direct measurement |
| 8 | Buying brief/buyer sample | Product specification | Product Dimensions / Product capacity | Direct measurement |
| 9 | Relevant protocol & standard | Vendor in-house testing | Test protocol, actual use, handle suspension, leak test 等 | Inspection |

不同模板里 Sample 段可能是 8 或 9 项。选择相近模板时保留其行数，除非新产品确实需要增删。

必检项带 `*`，不要删除。

#### Documentation 段

常见检查项：

| No. | Reference | Inspection item | Requirement |
|---|---|---|---|
| 1* | Specification format | Product specification | Checking product against product spec, whether all the component data is correct and complete state on product |
| 2 | Testing protocol or requirement | Testing report | Checking testing report for testing item integrity and accuracy |
| 3 | KAS IM template | IM if applicable | Correct component & assemble process with correct IM format |
| 4 | Product manual or documentation library | Warning, caution, care instruction | 复制产品包装或说明书上的 warning/care instruction |
| 5 | TBC | Other documentation if applicable | N/A |

如果测试报告还没回来，Testing report 结果填 `Pending`。

如果不需要 IM，填 `N/A`。

#### Package 段

常见检查项：

| No. | Reference | Inspection item | Requirement |
|---|---|---|---|
| 1* | Kmart Sustainable Packaging Principles & Standards | ECO package | Checking package without PVC, expanded polyestyrene (EPS, EPE), laminated carboard, photo and oxodegradable plastics, muti-layer polybag |
| 2 | ISTA | Drop test if required by QA | Required by QA according to department / category |
| 3 | Oversea decant requirement | Heap test for Oversea Decant project | F/H/W/T heap test 说明 |

Drop test 和 Heap test 如果没有完成，通常填 `Pending` 或 `N/A`，不要直接填 `Meet`。

底部固定保留：

```text
* the check point is necessary
```

### 4.5 产品分类填法

#### 塑料饭盒、便当盒、食品容器

常用字段风格：

- Requirement: `Weight:340g;Overall size:21.8*18*8.5cm / 1.6L`
- Component material: `PP, Silicone` 或按实际材料。
- Workmanship: `injection molding,printing,assemble`
- Test: `BPA test / FDA test`、`AS/NZS 8124.3`，按来源填写。
- Warning/care instruction: 和包装一致，例如 microwave、dishwasher、reheating 等说明。

#### 不锈钢杯、吸管杯、运动瓶、玻璃水杯

常用字段风格：

- Requirement: `Record actual measurement, no smaller than buyer requirement`
- Measurements: `9.7*9.1*25.1cm,0.429kg,960ml`
- Component material: `PP, Silicone, Stainless Steel`、`borosilicate glass+Silicone`
- Workmanship: `Welding, polish, Painting, Vacuum Furnace, Vacuum Testing Device`
- Tests: `AS/NZS 8124.3`、`12546-1`、`FDA`、leak test、insulation performance，按实际适用。
- Warning/care instruction 常见大写：`HAND WASH ONLY. NOT SUITABLE FOR MICROWAVE OR DISHWASHER.`

#### 午餐包、冷藏包、top loader、case & bottle set

常用字段风格：

- Measurements: `Weight:180g,size:24.5W)*10(D)*21(H)CM`
- Component material: `Polyester, PVC, PEVA, PE`、`Nylon`、`Zinc alloy`
- Workmanship: `Cutting, sewing, inspection, packaging, needle inspection`
- Tests: `EN 12546-2 Insulation performance`、`AS/NZS 8124.3`、`Colourfastness To Rubbing`、`FDA test`
- Vendor in-house testing 可写 `Handle suspension test: 5kgs` 等。
- Warning/care instruction 常见大写：`DO NOT WASH. WIPE CLEAN. DO NOT USE ABRASIVE CLEANING PRODUCTS. DO NOT DRY CLEAN.`

### 4.6 Checklist 质量自检

生成 Checklist 后逐项检查：

- 文件名含 keycode 和英文品名。
- sheet 名为 `Storage unit`。
- Item No、Description、Manufactory、Vendor、1st Cons Date、Inspector 已填。
- H5/K5 Checking Date 至少按样品阶段填入。
- E/F 样品阶段勾选 `√` 不要乱删。
- I/L 结果只用 `Meet`、`Not Meet`、`Pending`、`N/A`。
- `Not Meet` 必须有 Remark。
- Key Measurement 的尺寸、重量、容量和 Specification 一致。
- 材料和 Specification 的 Components List 一致。
- Warning/care instruction 与包装或说明书一致。
- 测试报告未完成时保持 `Pending`，不要写 `Meet`。
- 保留底部 `* the check point is necessary`。

## 5. GM Product Specification 文件写法

### 5.1 Workbook 结构

Specification 通常包含两个 sheet：

```text
Main Page
Chemicals
```

不要删除 `Chemicals` sheet。即使产品不含化学液体，也要保留这个 sheet 的模板说明。

Main Page 通常是 149 到 184 行左右，A 到 BB 左右的宽表。行数会随 Components List 的项目数变化，所以不能死记后续 section 的绝对行号，必须保持 section 顺序。

### 5.2 Main Page 固定章节

Main Page 的大章节顺序固定：

| Section | 标题 |
|---|---|
| 1 | PRODUCT IDENTIFICATION |
| 2 | SUPPLIER DETAILS |
| 3 | COMPONENTS LIST |
| 4 | PRODUCTS CONTAINING LIQUIDS, PASTES, CHEMICAL INGREDIENTS |
| 5 | PRODUCTS CONTAINING WOOD & PAPER |
| 6 | PRODUCTS CONTAINING MAGNETS |
| 7 | PRODUCTS CONTAINING PFAS |
| 8 | PRODUCTS CONTAINING POWER SUPPLY |
| 9 | PRODUCTS CONTAINING SMALL PART/BALL |
| 10 | PRODUCT STRUCTURE or CONSTRUCTION |
| 11 | LICENCED SOFTWARE |
| 12 | PACKAGING, ARTWORK, LABELLING |
| 13 | ATTACHMENTS PROVIDED WITH THE SPECIFICATION |
| 14 | FEATURES, FUNCTIONS, BENEFITS & GENERAL COMMENTS |
| 15 | SUPPLIER SIGN OFF & DECLARATION |

底部 `KMART DISCLOSURE & DISCLAIMER` 固定保留。

### 5.3 标题和日期

顶部固定标题：

```text
GENERAL MERCHANDISE
PRODUCT SPECIFICATION
Version 8, released: December 2024
Date:
```

规则：

- Date 使用业务来源日期，不要默认用当前日期。
- 如果复制模板，保留标题合并单元格和版本信息。
- 不要改成中文标题。

### 5.4 Product Identification 填法

常见字段：

| 字段 | 写法 |
|---|---|
| Brand | `ANKO` 或 `anko`，跟模板或来源一致 |
| Product Description | 英文品名，大写或保持来源格式 |
| Model or Item No | 没有来源时可留空 |
| Keycodes | keycode |
| APNs | 条码/APN，不能编造 |
| HS Code (or Tariff Code) | 海关编码，不能编造 |
| Product Dimensions | `L*W*Hcm` 或 `W)*D)*H)CM` 风格，按来源 |
| Attributes: Colour | 颜色或花型，例如 `BLUE CHECK`、`DINO`、`Brown` |
| Weight | `180g`、`0.429kg` 等，和 Checklist 一致 |

图片区固定包含：

- Image of product
- Image of Packaging
- Image of product from Top view
- Image of product from Left view
- Image of product Right View
- Image of Product from Bottom View

历史 spec 一般有 5 到 6 张图片。生成时应把真实图片放进对应占位区域；没有图片时不要用文字硬填图片位。

### 5.5 Supplier Details 填法

常见字段：

| 字段 | 历史写法 |
|---|---|
| Supplier Name | `ORIENTGROW DESIGN HOLDING CO.,LTD` |
| Factory Name | 按来源，例如 `Zhejiang Orientgrow New Material Co., Ltd.`、`YONGKANG FLY-CUP CO., LTD` |
| Name of Technician | `Linda Qian`、`Rita` 等，按来源 |
| Technician's Position | 常见 `QA`，没有来源可留空 |
| Technician's email | `SALES1@ORIENTGROW.COM`、`sales2@orientgrow.com`，按来源 |
| Contact's Phone No (1) | 供应商电话，按来源 |

不要把后台账号、密钥、服务器配置或其他 runtime 信息写入这些文件。

### 5.6 Components List 填法

Components List 是 Specification 最重要的业务区。

固定列包括：

| 列名 | 内容 |
|---|---|
| No. | 序号，模板中常用公式 `=ROW()-25` 或直接数字 |
| Components/ parts Description | 组件名 |
| Material | 材料 |
| Number of Pieces / (Qty) | 数量 |
| Dimension / (H x W x D) | 组件尺寸、面积、长度或件数 |
| weight | 组件重量 |
| tolerance% | 常见 `±5%` 或 `0.05` |
| Is this Critical components (*) (Yes/No) | 是否关键件 |
| Please provide explain how this component is critical ? | 关键原因 |
| Do you have separate component diagram highlighted critical dimensions? | 常见 `NO` |

组件行写法示例：

```text
Main fabric | Polyester+PVC | 1 | 0.253㎡ | 94 | ±5%
Zipper | Nylon | 1 | 0.65m | 12 | ±5% | Yes | Ensure smooth opening and closing of zippers
Body | borosilicate glass+Silicone | 1 | 8.9*8.9*25.1cm | 551G | 0.05 | Yes | Provide space for holding liquid.
lid | PP | 1 | 6.5*6.5*5.2cm | 24G | 0.05 | Yes | Prevent liquid from spilling.
Seal ring | Silicone | 1 | 5.9*5.9*0.2cm | 3G | 0.05 | Yes | Enhance the sealing effect.Prevent water leakage
```

组件区最后要有 `Total` 行：

- weight 合计应等于 Product Identification 的 Weight。
- 如果模板原来用 `=SUM(...)`，要保留并调整范围。
- 不要把 Total 行漏掉。

不同产品组件参考：

- Bottle / tumbler：Body、lid、Seal ring、Straw、Silicone plug、Stainless steel body、PP lid。
- Lunch bag / cold box：Main fabric、Lining、Foam、Piping、Zipper、Zipper Pull、Mesh fabric、Velcro、Elastic band、Webbing。
- Case & bottle set：包体组件加 bottle lid、straw、bottle body、silicone plug。
- Plastic bento box：Box body、lid、divider、cutlery、seal ring、clip 等，按实际结构。

关键件判断：

- 影响密封、承重、安全、开启关闭、食品接触、结构强度的组件可填 `Yes`。
- 关键原因写短句，不写长篇说明。
- 没有单独 critical dimension diagram 时填 `NO`。

### 5.7 合规 Yes/No 章节填法

这些章节通常有下拉项和公式。不要删除公式和公式提示。

#### Section 4: Liquids, pastes, chemical ingredients

注意：水杯、饭盒、空容器本身不代表“as sold to customer contains liquids”。如果产品销售时不含液体、膏体、化学成分，填：

```text
NO
```

SDS 和 supporting documents 通常也为 `NO`，除非实际有化学品、涂层声明或测试要求。

#### Section 5: Wood & Paper

如果产品没有木材或纸质关键组件，填 `NO`，后续 country/species/evidence 通常由公式或手填显示 `N/A`。

不要把普通纸吊牌或外箱直接当成产品木纸材料，除非客户模板明确要求。

#### Section 6: Magnets

没有磁铁时全部填 `NO`。

有磁铁时必须判断：

- 是否有两个或更多磁铁。
- 是否可能松脱。
- 是否是 small part。
- 是否 high-powered magnet。

缺少测试报告时不要写安全结论，保持 Pending 或要求补资料。

#### Section 7: PFAS

普通食品容器、包袋、杯类通常填 `NO`，但如果有防水、防污、不粘、涂层声明，要谨慎。

如果产品属于高风险 PFAS 范围但没有声明，不要自动填 `NO`，应列为待确认。

#### Section 8: Power Supply

非电产品填 `NO`。

如果有电池、纽扣电池、适配器，必须填写下方电源明细表，不能只写 `YES`。

#### Section 9: Small Part/Ball

常见字段：

- `Is the product appropriate for age less than 3 years old?`
- `Is the product contain/attach small part/ball?`
- `PRODUCT RISK ASSESSMENT CHECKLIST - POTENTIAL SMALL PART / BALL`

如果目标年龄不是 3 岁以下且没有小部件风险，通常填 `NO`、`N/A`。

#### Section 10: Product Structure or Construction

用于说明关键组装结构：

- 组件/部件。
- 图片。
- 连接方式，例如 stitching、glue、screw、welding、high-frequency hot pressing。
- assembled picture。

如果没有结构图，保留空白区域或按模板，不要删除整节。

#### Section 11: Licensed Software

普通非电子产品通常留空，不要删除。

#### Section 12: Packaging, Artwork, Labelling

Claims 区常见行：

- Size, Length, Volume
- Performance
- Materials (e.g Recycled, All new, Free from)
- Meets Australian Standards (or similar)
- Endorsements/Certifications
- Other

写法：

- `What is the claim?` 下写具体 claim，例如 `1000ML`。
- 右侧 proof / basis 可写 `by weight`、`fill hot water/ice block`、测试报告或包装依据。
- 没有证据的 marketing claim 不要随意填写。

#### Section 13: Attachments

常见附件类型：

- Exploded construction and component diagrams
- Safety Data Sheets
- Chemicals: Supporting documents/test reports
- Logging and wood-sourcing certificates / FSC
- Licensed Software: Certificates, Reports etc.
- Document(s) supporting claims
- Other documents

如果没有对应附件，不要为了完整而乱填。只在 `Please specify further` 里写真实附件名或说明。

#### Section 14: Features, Functions, Benefits & General Comments

通常可以留空，或写极短的功能说明。不要写营销文案。

#### Section 15: Supplier Sign Off & Declaration

保留声明原文、Name、Signature 区域和 disclaimer。没有实际签名时不要伪造。

### 5.8 Chemicals sheet 填法

`Chemicals` sheet 通常保持模板。

顶部字段会从 Main Page 引用：

- Brand
- Product Description
- Model/Item No

如果产品确实含化学成分，按模板填写：

- %
- Ingredient/Chemical
- CAS No
- AICS / AICIS
- C&L inventory
- CCID hazardous ingredient
- Comments

如果产品不含化学液体或化学成分，不要删除这个 sheet，也不要清掉模板说明和 example。

### 5.9 Specification 质量自检

生成 Specification 后逐项检查：

- 文件名含 `GM PRODUCT SPECIFICTION FORM Version 8.2`。
- sheet 包含 `Main Page` 和 `Chemicals`。
- Date、Brand、Product Description、Keycodes、APNs、HS Code、Dimensions、Colour、Weight 已按来源填写。
- Supplier Details 与来源一致。
- 图片占位区已放真实产品/包装/视角图，或明确缺图。
- Components List 组件完整，Total weight 与产品重量一致。
- tolerance 写法与模板一致，常见 `±5%` 或 `0.05`。
- critical components 的 Yes/No 和原因合理。
- Section 4 到 9 的 YES/NO/N/A 与产品实际风险一致。
- 未完成的测试、报告、附件不写成已完成。
- Section 12 的 claims 有证据。
- Section 13 附件只写真实存在的文件。
- `Chemicals` sheet 保留。
- 公式、数据验证、合并单元格、边框、行高列宽未被破坏。

## 6. Checklist 与 Specification 之间的一致性

如果同一产品同时生成两份文件，必须交叉核对：

| 信息 | 应一致的位置 |
|---|---|
| keycode | Checklist Item No；Spec Keycodes；文件名 |
| 英文品名 | Checklist Description；Spec Product Description；文件名 |
| 工厂名 | Checklist Manufactory；Spec Factory Name |
| Vendor / Supplier | Checklist Vendor；Spec Supplier Name |
| 尺寸 | Checklist Key Measurement；Spec Product Dimensions |
| 重量 | Checklist Key Measurement；Spec Weight；Spec Components Total |
| 容量 | Checklist Key Measurement；Spec Packaging claim / Product Description |
| 材料 | Checklist Component material；Spec Components List |
| 测试项 | Checklist Relevant protocol；Spec claims / attachments / compliance sections |
| warning/care instruction | Checklist Documentation；包装图或 Spec claims |

不一致时优先回到来源文件判断；不能凭感觉修。

## 7. MiniMax agent 工作流程

每次生成新文件时按这个流程：

1. 读取用户给的产品资料：keycode、品名、图片、买手 brief、APN、HS Code、尺寸、重量、材料、工厂、测试报告、包装说明。
2. 判断文件类型：Checklist、Specification，或两者都要。
3. 从本目录选相近旧模板。
4. 建立事实表，不确定的字段标记为 `待确认`。
5. 复制模板并替换可确认字段。
6. 对缺失字段采取保守策略：空白、`Pending`、`N/A`，不要编造。
7. 生成后做一致性检查和质量自检。
8. 输出 `.xlsx` 文件，并附一份简短说明：已填内容、待确认字段、缺失资料。

### 7.1 事实表建议字段

MiniMax 内部应先整理这些字段：

```text
Document type:
Keycode:
Product description:
Chinese description:
Brand:
APN:
HS Code:
Factory name:
Supplier name:
Technician:
Technician email:
Phone:
First cons date:
Checking date QA:
Checking date seal:
Inspector:
Overall dimensions:
Weight:
Capacity:
Colour / pattern:
Materials:
Components:
Workmanship:
Applicable tests:
Warnings / care instructions:
Packaging claims:
Attachments:
Images available:
Unconfirmed fields:
```

### 7.2 需要追问或标记待确认的情况

遇到以下情况，不要直接生成“看起来完整”的假资料：

- 没有 APN。
- 没有 HS Code。
- 没有真实尺寸/重量。
- 没有材料明细。
- 没有工厂名。
- 没有测试报告但用户要求结果为 Meet。
- 没有产品图片但 spec 需要图片。
- 组件重量加总与产品重量差异明显。
- 包装 claim 没有证据。

可以先生成草稿，但必须在说明里列出待确认字段。

## 8. 语言和格式细节

### 8.1 日期

使用来源日期，常见格式：

```text
2026-04-08
2026.04.26
2026-05-05
```

Excel 单元格可保留日期对象。不要自动替换成当前日期，除非用户说“今天”或明确要求。

### 8.2 尺寸、重量、容量

保留历史文件的紧凑写法：

```text
21.8*18*8.5cm / 1.6L
9.7*9.1*25.1cm,0.429kg,960ml
24.5W)*10(D)*21(H)CM
Weight:180g,size:24.5W)*10(D)*21(H)CM
```

不要把它改成完整自然语言。

### 8.3 材料

材料写短语：

```text
PP, Silicone
PP（70%均聚，30%共聚）
Polyester+PVC
30%Nylon+70%Polyester
70% Polyester + 30% latex thread
borosilicate glass+Silicone
```

材料来源不确定时不要猜。

### 8.4 测试名称

常见测试和协议：

```text
BPA test
FDA test
AS/NZS 8124.3
EN 12546-2 Insulation performance
Colourfastness To Rubbing
ISTA
Handle suspension test: 5kgs
Vendor in-house testing
```

只填适用于产品的项目。测试报告未回时结果为 `Pending`。

### 8.5 Warning / Care instruction

直接来自包装、说明书或 buyer requirement，风格通常是英文大写短句：

```text
HAND WASH ONLY. NOT SUITABLE FOR MICROWAVE OR DISHWASHER.
DO NOT WASH. WIPE CLEAN. DO NOT USE ABRASIVE CLEANING PRODUCTS. DO NOT DRY CLEAN.
Open the lid before reheating in microwave.Ensure all packaging is removed.
```

不要根据常识自行扩写安全警告。

## 9. 常见错误清单

MiniMax agent 必须避免：

- 把 `SPECIFICTION` 自动改成 `SPECIFICATION` 导致命名风格不像历史文件。
- 把 Checklist 结果写成 `Pass`、`OK`、`Fail`。
- 把没有报告的测试写成 `Meet`。
- 根据相似产品编 APN、HS Code 或材料。
- 删除 `Chemicals` sheet。
- 清除 Specification 里的公式、下拉项或隐藏提示。
- 把空水杯、空饭盒误判为 “as sold contains liquids”。
- 过度润色模板英文，导致不像原始 Kmart/GM 表格。
- 把中文解释写进大量英文模板单元格。
- 只看文件名，不核对 Components Total、Checklist measurement 和 Spec weight 是否一致。
- 在 Remark 里写长段推理。Remark 应该短、具体、可执行。

## 10. 输出给用户时的说明模板

生成完成后，MiniMax 可以用这种简短说明：

```text
已根据 <模板文件名> 生成：
- Checklist: <文件名>
- Specification: <文件名>

已填：keycode、description、factory、supplier、尺寸、重量、材料、组件、检查结果、包装/警示信息。
待确认：APN、HS Code、测试报告、缺少的产品视角图。
注意：未确认的测试项已保持 Pending，未适用项目已填 N/A。
```

如果只有一份文件，就只列一份。

## 11. 最终判断标准

一份合格的新 Checklist / Specification 文件应满足：

- 打开后视觉上像本目录里的旧文件，而不是新做的普通 Excel。
- 所有固定模板文案和 section 顺序保持一致。
- 产品事实来自来源资料，不是模型猜测。
- 缺失信息被保守处理。
- Checklist 的结果列可被 QA 直接审阅。
- Specification 的 Components List 能解释产品由什么组成、每个组件重量/尺寸/材料是什么。
- 两份文件之间没有关键字段冲突。

只要不确定，就保持空白、`Pending`、`N/A`，并把待确认项告诉用户。不要为了“完整”牺牲真实性。
