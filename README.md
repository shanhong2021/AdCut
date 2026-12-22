# AdCut — 电视剧自动去广告工具

自动识别本地录制的电视剧视频中的整段插播广告、平台出品片头与片头贴片广告，并一键无损/精确裁剪合并。纯 Python 实现，只依赖 `ffmpeg`，自带图形界面（支持拖拽、批量、自选输出目录）。

> 仅用于处理自己本地录制/拥有版权的视频文件；不提供任何下载功能，不支持也不尝试绕过任何平台 DRM 加密内容。

## 功能特性

- **自动识别广告**：多信号融合（画面 + 音频 + 重复画面 + 画框包装 + 平台片头），无需手工标注
- **三种使用方式**：桌面拖拽版 GUI、简易窗口版 GUI、命令行
- **批量处理**：一次可处理多集，输出到原目录或指定文件夹
- **音画严格同步**：默认精确重编码模式（逐段 trim + concat），避免关键帧切点导致的音画/字幕错位
- **输出检测报告**：每集生成 `*_广告报告.json`，记录每段广告起止时间、置信度、判断依据
- **安全护栏**：候选广告占比过高时自动收紧阈值，宁可少删也不误伤正片

## 识别原理

以 0.5 秒为决策网格，逐窗提取特征后再做「相对全片基线的持续性少数派异常」检测：

| 维度 | 特征 |
| --- | --- |
| 画面（128×72 @ 2fps） | 亮度、饱和度、边缘密度、帧间差、黑帧率、dHash 画面指纹、边缘/中心帧间差比（识别固定画框包装广告） |
| 音频（8kHz 单声道） | 响度(dBFS)、静音比例、过零率、频谱质心、音量波动 |
| 结构信号 | 重复画面匹配（重复投放的广告素材）、黑场/静音切点、广告时长先验（15/30/60s 等）、片头片尾降权 |
| 专用规则 | 开头平台出品台标（“腾讯视频 出品”）固定剔除；90–106s 处「画框贴片」单独识别 |

平滑窗口会使异常分在广告首尾提前回落，因此对检测出的广告段两端做了小幅外扩以消除残留帧。

## 安装

1. 安装 Python 3.10+（Windows 下需带 tkinter 的发行版）
2. 安装依赖：

```bash
pip install -r requirements.txt
```

`imageio-ffmpeg` 会自带一份 ffmpeg 二进制，无需单独安装 ffmpeg；也可以用环境变量 `ADCUT_FFMPEG` 或界面里的配置指定已安装的 `ffmpeg.exe`。

## 使用

### 方式一：桌面拖拽版（推荐）

```bash
python app.py
```

- 把视频文件直接拖进窗口（可一次拖多个），或点「添加视频...」多选
- 选择输出位置：原视频同文件夹 / 指定文件夹
- 点「开始处理」，完成后点「打开输出文件夹」直达成品
- 支持打包成独立 exe（见下文）

### 方式二：简易窗口版

```bash
python adcut_gui.py
```

选视频 → 点「开始处理」→ 自动输出到原视频同目录。

### 方式三：命令行

```bash
python adcut.py "D:\剧集\第01集.mp4"
python adcut.py "第01集.mp4" --dry-run            # 只检测，输出广告时间段，不剪辑
python adcut.py "第01集.mp4" --threshold 0.45     # 阈值更低更激进
python adcut.py a.mp4 b.mp4 c.mp4                  # 批量
python adcut.py "第01集.mp4" -o "D:\out\第01集_clean.mp4"
```

常用参数：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--dry-run` | — | 仅检测并打印广告段与置信度 |
| `--threshold` | `0.5` | 广告判定阈值 0.2–0.8，越低越激进（漏删少、误删略增） |
| `--min-ad` / `--max-ad` | `10` / `240` | 最短/最长广告段秒数 |
| `--fast` | 关 | 快速无损模式（stream copy，不重编码；切点按关键帧对齐，可能音画错位，不推荐） |
| `--keep-intro` | 关 | 保留开头的平台出品台标（默认剔除） |
| `--no-repeat` | 关 | 关闭重复画面匹配 |
| `--ffmpeg` | 自动 | 指定 ffmpeg.exe 路径 |

输出默认保存在原视频同目录：`原文件名_去广告.mp4` + `原文件名_广告报告.json`，原文件不会改动。

## 打包独立 exe（Windows）

```bash
pip install pyinstaller
pyinstaller --noconfirm --clean --windowed --onefile --icon assets/AdCut.ico --name AdCut ^
  --collect-data tkinterdnd2 --hidden-import tkinterdnd2 --add-data "adcut;adcut" app.py
```

如需 exe 自带 ffmpeg，把一份 `ffmpeg.exe` 放到 `AdCut.exe` 同级的 `bin\` 目录即可（程序优先读取 `bin\ffmpeg.exe`，其次 `ADCUT_FFMPEG`，最后回退到 `imageio_ffmpeg` 自带的二进制）。

## 目录结构

```
AdCut/
├─ adcut/
│  ├─ features.py      画面/音频特征提取
│  ├─ detector.py      广告段检测与边界修正
│  ├─ cutter.py        单次 filter_complex 精确重编码 / 无损快速裁剪
│  ├─ cutter_seg.py    逐段重编码再 concat（大文件更稳、音画严格同步）
│  ├─ ffmpeg_utils.py  ffmpeg 定位、探测、执行封装
│  └─ cli.py           命令行入口与流程编排
├─ app.py              桌面拖拽版（TkinterDnD）
├─ adcut_gui.py        简易窗口版（Tkinter）
├─ adcut.py            命令行顶层入口
├─ assets/             应用图标
├─ requirements.txt
└─ README.md
```

## 已知限制

- 纯信号分析无法做到 100% 准确：与正片风格高度接近、无黑场无静音的广告可能漏检；建议先用 `--dry-run` 查看报告，按需微调 `--threshold`。
- 默认精确模式会重编码，画质有极轻微二次压缩且耗时较长；对画质/速度敏感可使用 `--fast`（但需接受关键帧切点误差）。
- 仅处理整段插播广告与固定画框包装广告，不做画面内角标擦除/OCR 文字遮挡。

## 许可

[MIT](LICENSE)
