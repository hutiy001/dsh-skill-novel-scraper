# 小说抓取器技能（DSH 插件）

把网页小说抓取流程做成 **DSH 全局技能**：任何智能体、任何会话都能在技能目录中发现并加载它，不需要改预设、不需要重启。

- 技能名：`novel-scraper`
- 插件 id：`skill-novel-scraper`
- 包名：`dsh-skill-novel-scraper`

## 它能做什么

两种入口：

| 入口 | 用法 | 适用 |
|---|---|---|
| **只给书名** | 「把《凡人修仙传》抓下来」 | 脚本用必应 RSS 搜候选站，按**章节数 + 书名匹配度 + 抽样正文有效率**打分择优，再抓全书 |
| **给目录页 URL** | 「抓一下这个网址的章节」 | 走确定性流程，少一次评估 |

抓取后经三层广告清洗（整行噪声 → 段内广告 → 重复水印）剥离站点水印，合并为阅读器友好的单个 UTF-8 TXT。**默认不内嵌纯文本目录**，让阅读器自己扫描「第N章」生成章节书签——否则同一章号出现两次，点目录会跳到开头那一行。

附带两个后处理脚本：

- `decode_fanqie.py`：番茄小说网页版的私有区字体反混淆（`@font-face` 把 372 个常用字换成 U+E3E8 起的私有码位），内置离线字库，零第三方依赖。
- `to_simplified.py`：采集稿里约 1% 的繁体残留清理，逐字保守模式，不动词组、不改标点风格。

## 安装

### 方式一：本地目录（开发调试）

DSH **Plugins** 页面 → **Add plugin** → 选择本仓库根目录。

### 方式二：装进用户级技能目录（最省事）

本插件本质是把 `assets/novel-scraper/` 注册成运行时技能。若只想用技能、不要插件条目，也可以直接把该目录复制成普通技能：

```powershell
Copy-Item -Recurse .\assets\novel-scraper "$env:USERPROFILE\.dsh\skills\novel-scraper"
```

两种方式效果相同；插件方式的额外好处是能随包分发、有独立图标与详情页。

## 环境要求

- **Python 3.8 及以上**，核心脚本**只用标准库**，无需 `pip install`。
- 可选：`pip install zhconv`，繁简清洗更准（不装则用内建映射表）。

验证：

```powershell
python "<包目录>\assets\novel-scraper\scripts\novel_grab.py" --help
```

## 包内结构

```
.
├── package.json           # DSH bundle 清单
├── cordis.patch.yml       # 只插一行：注册技能 provider
├── index.js               # Host half：从 assets/ 读 SKILL.md 注册到 ctx.skills
├── icon.svg               # 插件图标
├── locale/
│   ├── zh.json            # 中文标题/描述/详情页
│   └── en.json            # 英文标题/描述/详情页
├── docs/
│   ├── DETAIL.md          # 英文详情页（单图）
│   ├── DETAIL.zh.md       # 中文详情页（单图）
│   └── preview.svg        # 详情页配图
└── assets/
    └── novel-scraper/     # 技能本体
        ├── SKILL.md
        ├── README.md
        ├── references/troubleshooting.md
        └── scripts/
            ├── novel_grab.py
            ├── decode_fanqie.py
            ├── fanqie_charset.json
            └── to_simplified.py
```

## 实现说明

`index.js` 在 `apply()` 里调用 `ctx.skills.registerProvider()` 注册运行时技能，正文**每次加载都从 `assets/novel-scraper/SKILL.md` 重读**——改 SKILL.md 立即生效，不用改版本号、不用重装、不用重启。只有改 `index.js` 才需要重装 bundle。

两个易错点已固化在代码里：

1. `fileURLToPath(new URL('./assets/', import.meta.url))` 必须用 `'./assets/'`。写成 `'../assets/'` 在包根 `index.js` 里会解析到**父目录**。
2. 技能注册的 `resourceBase` 指向 `assets/novel-scraper/`，技能正文里写的 `scripts/novel_grab.py` 才能被正确解析。

## 使用边界

- 只抓取用户有权访问的公开内容；**不绕过付费墙、登录墙或验证码**。
- 番茄小说第 11 章起只给约 169 字试读片段，这是源站策略而非抓取失败，脚本会如实标注而不用别的内容冒充正文。
- 控制频率（`--workers` / `--delay`），别给站点压力。
- 结果仅供个人阅读。站点明确禁止抓取时应停止并说明。

## 许可

MIT。技能本体源自 `novel-scraper` 便携版，本仓库将其适配为 DSH 插件形态。
