# Illustrator Local Agent

在 Windows 上通过 MCP 调用本机 Adobe Illustrator。适合把图形检查、变量换版、外观调整和交付导出拆成可独立调用的步骤。

## 安装

需要已可正常运行的 Illustrator 2026 和 64 位 Python 3.12。在仓库目录执行：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

在 MCP 客户端加入 stdio 服务器，`command` 指向这个虚拟环境的 Python 绝对路径，`args` 填 `["-X", "utf8", "-B", "C:/path/illustrator_mcp.py"]`。若 Illustrator 安装在其他目录，用服务器环境变量 `ILLUSTRATOR_INSTALL` 指向应用目录。

## 操作

- 用 `illustrator_status` 和 `illustrator_open_document` 建立连接。后续按工具要求传入绝对路径或返回的文档标识。
- `illustrator_create_datasets` 从 UTF-8 CSV 构造原生变量和数据集，支持文字、显隐和链接图片。
- `illustrator_inspect_appearance` 读取已保存 AI 中命名对象的复合外观。用返回的 `revision` 和行号调用 `illustrator_edit_appearance`，编辑描边宽度、已有 CMYK 颜色、可切换的显示状态、不透明度或原生 Round Corners 的半径。结果保存为新 AI，保留其他外观记录，并给该对象使用的新图形样式分配独立名称。
- `illustrator_list_graphic_styles`、`illustrator_apply_graphic_style`、`illustrator_add_round_corners_effect` 和 `illustrator_set_opacity_mask_clip` 可处理整组图形样式、实时圆角与已有蒙版的 Clip。
- `illustrator_print_preflight` 查看文档色彩空间、链接、实时文字与已安装的 PDF 预设。用 `illustrator_export_artboards` 输出 PNG、JPEG、SVG、EPS、常规 PDF。印前 PDF/X 需要在 Illustrator 的原生 PDF 保存界面选择相应预设并做成品预检。

逐层编辑路径经 Illustrator 30.0.0 验收。原生测试修改了一个多描边对象的一条描边宽度与 CMYK，以及一个实时圆角参数。另存重开后两个路径仍可编辑，另一条路径的外观和渲染像素保持一致。工具能列出一些没有可编辑参数的第三方效果，出现未知结构时会返回具体原因。

外观读取与更改需要 Illustrator 保存过的 AI。适配器在副本上提取该版本的原生外观记录，再让 Illustrator 应用、重新渲染和验证保存结果。自定义 SDK、其他版本的文件布局，以及不在返回 `editable` 列表中的参数需要单独验证。

- [Adobe 外观属性](https://helpx.adobe.com/illustrator/using/appearance-attributes.html)
- [Adobe Illustrator SDK 入口](https://developer.adobe.com/illustrator/)
- [Adobe PDF 导出预设](https://helpx.adobe.com/illustrator/desktop/save-and-export/export-files-to-different-formats/adobe-pdf-presets.html)
- [Adobe 社区的 ExtendScript 外观讨论](https://community.adobe.com/questions-652/is-there-an-official-extendscript-api-to-detect-opacity-masks-live-effects-and-complex-appearances-on-illustrator-objects-without-installing-a-plug-in-1652945)

上游 Illustrator MCP 与透明度蒙版动作的作者和许可见 `vendor/illustrator/`。PyMuPDF 和其余运行时依赖按各自许可安装。Adobe 应用由用户安装。
