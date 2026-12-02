# UI 视觉验收记录

截图来自本地隔离的公开阅读器与相同的离线测试数据，未连接 SEC。修改前为 main，修改后为本 PR。截图为浏览器实际渲染的整页画面；窗口宽度为 390px（移动端）、1440px（桌面端），长名称另外覆盖 320px 与 768px。

测试目录中的 Amazon 无财报和超长名称发行人为专门构造的界面状态，不表示生产数据或真实发行人。Apple、Adobe 使用仓库内已核验资料。以下是响应式浏览器视口检查，不等同于真实 iPhone/iPad Safari 设备实测。

## 修改前后对照

| 页面和主题 | 修改前 | 修改后 |
| --- | --- | --- |
| Apple 桌面・白天 | [查看](before-apple-desktop-light.jpg) | [查看](after-apple-desktop-light.jpg) |
| Apple 桌面・夜间 | [查看](before-apple-desktop-dark.jpg) | [查看](after-apple-desktop-dark.jpg) |
| Apple 移动・白天 | [查看](before-apple-mobile-light.jpg) | [查看](after-apple-mobile-light.jpg) |
| Apple 移动・夜间 | [查看](before-apple-mobile-dark.jpg) | [查看](after-apple-mobile-dark.jpg) |
| Alphabet 桌面・白天 | [查看](before-alphabet-desktop-light.jpg) | [查看](after-alphabet-desktop-light.jpg) |
| Alphabet 桌面・夜间 | [查看](before-alphabet-desktop-dark.jpg) | [查看](after-alphabet-desktop-dark.jpg) |
| Alphabet 移动・白天 | [查看](before-alphabet-mobile-light.jpg) | [查看](after-alphabet-mobile-light.jpg) |
| Alphabet 移动・夜间 | [查看](before-alphabet-mobile-dark.jpg) | [查看](after-alphabet-mobile-dark.jpg) |

## 其他状态

| 状态 | 桌面白天 | 桌面夜间 | 移动白天 | 移动夜间 |
| --- | --- | --- | --- | --- |
| Adobe 单份财报 | [查看](after-adobe-desktop-light.jpg) | [查看](after-adobe-desktop-dark.jpg) | [查看](after-adobe-mobile-light.jpg) | [查看](after-adobe-mobile-dark.jpg) |
| Amazon 无财报夹具 | [查看](after-amazon-desktop-light.jpg) | [查看](after-amazon-desktop-dark.jpg) | [查看](after-amazon-mobile-light.jpg) | [查看](after-amazon-mobile-dark.jpg) |

- 长名称：[320px 白天](after-long-320-light.jpg)、[320px 夜间](after-long-320-dark.jpg)、[768px 白天](after-long-768-light.jpg)、[768px 夜间](after-long-768-dark.jpg)。
- 搜索无结果：[移动白天](after-search-empty-mobile-light.jpg)、[移动夜间](after-search-empty-mobile-dark.jpg)。
- [Apple 历史财报的财务栏目](after-apple-history-financial-mobile-dark.jpg)。

## 检查结果

- 320、390、768、1440px 的代表性页面检查未出现文档横向溢出；公司长名称自然换行。
- 页脚包含 hiwd 链接及白天、夜间文字选项，处于文档流中；顶部没有主站和主题控件。
- 唯一搜索结果直接打开；无财报时隐藏报告选择和空栏目；键盘焦点通过下划线提示。
- 在离线浏览器选择 Apple 2025 年报后，报告数字、原文与 URL 中 accession 一致；重新加载保留指定版本。
- 移动端栏目切换后仅当前栏目显示选中线。搜索、阅读、单位切换和版本读取的请求范围另由前端离线回归覆盖。
