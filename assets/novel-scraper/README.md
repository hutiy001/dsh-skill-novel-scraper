# novel-scraper 小说抓取器

## 一、安装位置

本目录就是技能根目录（下文记作 `<skill>`）。两种装法：

- **插件方式**：随插件包安装，位于 `<包目录>/assets/novel-scraper/`，由插件在 `ctx.skills` 注册。
- **普通技能方式**：把本目录整个复制到 DSH 用户级技能目录 `%USERPROFILE%\.dsh\skills\novel-scraper`，DSH 会自动扫描，无需改版本号、无需重装，放入后新开一个会话即可触发。

## 二、环境要求

- **Python 3.8 及以上**。Windows 上 `python` 若指向 Microsoft Store 占位程序，改用 `py -3` 或显式写解释器绝对路径。
- 核心脚本只用 Python 标准库，**不需要** `pip install` 任何东西。
- 可选增强：`pip install zhconv`，用于更准确的简繁清洗；不装也有内建映射表，不影响抓取。

## 三、验证是否装好

```powershell
python "<skill>\scripts\novel_grab.py" --help
```

能打印出参数列表即安装成功。

## 四、包内文件说明

| 文件 | 作用 |
|---|---|
| `SKILL.md` | 技能入口，包含完整使用策略与参数表 |
| `scripts/novel_grab.py` | 主程序：自动找源、抓取、清洗广告、合并 TXT |
| `scripts/decode_fanqie.py` + `fanqie_charset.json` | 番茄小说网页版字体混淆还原（离线字库） |
| `scripts/to_simplified.py` | 采集稿繁体残留清理 |
| `references/troubleshooting.md` | 目录识别失败、乱码、选择器定位等排查手册 |

## 五、小提示

- 本包不含运行缓存 `__pycache__`，首次运行会自动生成，属正常现象。
- 若技能没被识别，检查 `SKILL.md` 前置元数据（frontmatter）里的 `name` 与 `description` 是否存在且非空——DSH 只认这两个字段，其余字段（`display_name`、`triggers` 等）会被忽略。
- 使用时若报找不到 `python`，先确认 Python 已加入 PATH，或把命令里的 `python` 换成 `py -3`。
- 番茄小说第 11 章起源站只给约 169 字试读片段，这是站点策略，脚本会如实标注而不冒充正文。
