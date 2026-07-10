## 库

### 工具

- **zotero**：存放和管理原始文献.pdf
- **obsidian**：存放转换后的md文件，便于AI检索和读取，作为最终的AI知识库
- **Marker/Docling**：将pdf转换为md文件
- **PyMuPDF4LLM**：可选
- **Python**：自动化脚本编写

### 目标

1. **建立从zotero到obsidain的科研文献自动转换流水线，将原始文献从pdf文件转换为LLM易读的md文件，同时保留原始文献的结构和图表**
2. **将编写好的脚本封装为obsidian插件，支持手动选择zotero中的文献进行转换和导入**

### 流水线

**Zotero → Marker/Docling → Markdown → Obsidian → AI知识抽取 → 文献知识图谱**

### 关键

**通过自动化脚本将zotero中的文献转换为md文件并导出到obsidian仓库中**

