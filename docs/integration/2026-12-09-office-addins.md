# Word / WPS 插件

在 Word 或 WPS 文字里打开侧栏，对当前文档脱敏、逐项复核、还原，不用导出再导入。

## 支持情况

| 项目 | 状态 |
| --- | --- |
| 后端接口、配对令牌、安装注册 | 已实现，有 `tests/test_office_addin.py` 覆盖 |
| 侧栏界面、首次使用指引 | 已实现，浏览器试用模式下可走通脱敏、定位、单项关闭、再次脱敏、还原 |
| WPS 文字（macOS） | 已在真实 WPS 中使用过，并据此修正了识别和侧栏跟随当前文档；最新版本尚未在 WPS 中复测 |
| WPS 文字（Windows、Linux） | 安装路径已写，**尚未在真实 WPS 中验证** |
| Word（macOS 旁加载、Windows 注册表） | 代码已写，**尚未在真实 Word 中验证** |
| 打包 | 打包配置已包含插件静态文件 |

## 怎么装

工作台「工具接入」页有「Word / WPS 插件」卡片，点「安装」。装完要完全退出并重新打开 Word / WPS。

- WPS：往 `jsaddons/publish.xml` 里合并一条 `jspluginonline` 记录（名字 `TuominRedact`），不动其他插件的记录。
  - macOS：`~/Library/Containers/com.kingsoft.wpsoffice.mac/Data/.kingsoft/wps/jsaddons/`
  - Windows：`%APPDATA%\kingsoft\wps\jsaddons\`
  - Linux：`~/.local/share/Kingsoft/wps/jsaddons/`
- Word（macOS）：把清单写到 `~/Library/Containers/com.microsoft.Word/Data/Documents/wef/<Id>.manifest.xml`。
- Word（Windows）：清单写到数据目录的 `office-addin/`，再登记到 `HKCU\Software\Microsoft\Office\16.0\WEF\Developer`。

写入都是"同目录临时文件再改名"，失败时原有配置不变。演示模式下安装、移除、更新一律拒绝。

注册信息里带着网关端口。桌面版启动时会调 `POST /admin/office-addin/refresh`，把已安装但端口或版本过期的注册更新掉；没装过的宿主不会被装上。WPS 和 Word 只在启动时读注册，所以端口变了以后要重开一次。

## 信任模型

插件页面是本机的可信界面，和剪贴板快捷键同一级：它运行在用户自己的 Word / WPS 里，本来就拿着文档原文，所以接口会把原文和占位符的对应关系返回给它。能力令牌那套 `/api/v1` 不这么做，两边互不通用。

- 配对令牌存在数据目录的 `office-addin.json`（仅本人可读），并写进插件地址的路径里：`/office-addin/t/<令牌>/…`。页面从自己的地址里取出令牌，放在自定义请求头 `x-tuomin-addin-token` 里。
- `/office-addin/api/*` 要求这个请求头，并检查 `Host` 是回环地址。别的网页发不出自定义请求头（过不了预检），也读不到这个地址。
- 管理令牌打不开插件接口，插件令牌也打不开管理接口。
- 静态文件是公开代码，不校验令牌；令牌过期时页面能打开，但所有接口返回 401，页面提示重新安装。
- 审计和调用账本只记数量和文档记录编号，不记原文（有测试）。

## 接口

| 路径 | 作用 |
| --- | --- |
| `GET /office-addin/api/status` | 版本、可选词典、占位符格式 |
| `POST /office-addin/api/redact` | 传文档文字，返回替换指令 `ops` 和文档记录编号 `doc_id` |
| `POST /office-addin/api/doc` | 这份文档的占位符表，用于重新打开侧栏时恢复列表 |
| `POST /office-addin/api/restore` | 传文档里的占位符，返回原文 |
| `POST /office-addin/api/exclude` | 记住某个原文在这份文档里不脱敏 |
| `GET/POST /admin/office-addin[/install\|uninstall\|refresh\|dev-url]` | 安装注册，走管理令牌 |

`doc_id` 就是一个命名空间编号，存在文档的自定义属性 `TUOMIN_DOC_ID` 里（Word 用加载项设置）。映射存在 `office-addin/` 子目录的加密存储里，保留期跟工作台任务一样（`TUOMIN_DOCUMENT_TTL`，默认 365 天）。

## 写回文档的做法

识别是按位置的（同一串数字在"账号："后面才算账号），但 Word 和 WPS 只能按文字查找。所以 `ops` 里每一项写明：这段文字在全文出现 `total` 次，要换其中第 `nth` 个（`null` 表示全部）。宿主先在没改动的文档上把所有位置找齐，再从后往前替换。宿主找到的次数和 `total` 对不上时全部替换，宁可多换不漏换。

脱敏跑两遍：第一遍认出的值在第二遍里是"已知值"，于是同一个公司名不会一处是 `<SUPPLIER_001>`、另一处是 `<ORG_003>`，一次点击的结果和再点一次的结果一致。同一段文字被两个来源各给了一个占位符时，按融合优先级留强的那个。

文档里已有的占位符不会被再次处理（按占位符切段后分别识别）。不属于这份文档的占位符会在界面上提示。

开着修订时，替换会变成"删除原文加插入占位符"，原文仍在文件里。WPS 下替换期间临时关掉修订，做完恢复；Word 在支持 WordApi 1.4 时同样处理，否则提示用户外发前接受修订。文档里已有的未处理修订不会被脱敏，界面会提示。

## 范围与已知限制

- WPS 处理所有"故事"：正文、页眉页脚、文本框、脚注尾注、批注。Word 只处理正文和各节的页眉页脚，文本框和脚注没有处理。
- 超过 255 个字符或跨段落的命中没法用查找定位，会留在原文并在界面上列出。
- 表格里"列头在上、值在下"的裸账号这类情况没有接表头线索（文件工作台有），按行排列的"标签单元格 + 值单元格"能识别。
- 单项关闭只对这份文档生效，没有全局白名单。
- 没有文档记录编号的文档（比如 AI 新生成的文件）不能在插件里还原，要到工作台用回填。
- 没有划词补充脱敏、同一主体的拆分合并、跨文档共用一套占位符。
- Word 的 Office.js 没有放进仓库：优先加载 `office_addin_static/vendor/office-js/office.js`，没有就从微软官方地址加载。内网或离线分发要把它放进去。

## 浏览器试用

不装 Word 或 WPS 也能看界面、跑流程：

```bash
curl -s -X POST -H "x-tuomin-admin-token: <管理令牌>" http://127.0.0.1:<端口>/admin/office-addin/dev-url
```

返回的地址带 `?host=mock`，页面左边是一份可编辑的合成合同，右边是侧栏。

## 代码位置

- `src/tuomin_gateway/office_addin.py`：令牌、注册文件的合并与写入、替换指令。
- `src/tuomin_gateway/service/office_addin.py`：接口。
- `src/tuomin_gateway/service/office_addin_static/`：侧栏页面；`host-wps.js`、`host-word.js`、`host-mock.js` 是三个宿主适配，`tour.js` 是首次使用指引，`wps/` 是 WPS 的功能区入口。
- `SessionRedactor.mask(..., spans_out=)`：新增的可选参数，返回本次替换的位置和原文，只给这类可信界面用。
