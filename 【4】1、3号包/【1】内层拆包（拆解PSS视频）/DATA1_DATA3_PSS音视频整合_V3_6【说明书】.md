# DATA1_DATA3_PSS音视频整合_V3_6 使用说明书

## 一、常用命令

以下命令均在脚本所在目录打开 CMD 后运行。DATA1 / DATA3 使用同一份脚本，只需切换 `--package`。

### DATA1：默认 MPG + raw（最快，视频流直接拷贝）

```bat
python DATA1_DATA3_PSS音视频整合_V3_6.py --package DATA1
```

### DATA3：默认 MPG + raw

```bat
python DATA1_DATA3_PSS音视频整合_V3_6.py --package DATA3
```

### DATA1：MPG + IVTC（同时生成 `_raw` 对照）

```bat
python DATA1_DATA3_PSS音视频整合_V3_6.py --package DATA1 --preview-format mpg --video-mode ivtc
```

### DATA1：MOV + IVTC（ProRes 422 HQ + PCM）

```bat
python DATA1_DATA3_PSS音视频整合_V3_6.py --package DATA1 --preview-format mov --video-mode ivtc
```

### DATA1：MP4 + IVTC

```bat
python DATA1_DATA3_PSS音视频整合_V3_6.py --package DATA1 --preview-format mp4 --video-mode ivtc
```

### DATA1：只处理 C1_1.PSS

```bat
python DATA1_DATA3_PSS音视频整合_V3_6.py --package DATA1 --only C1_1.PSS --preview-format mov --video-mode ivtc
```

### DATA3：指定输入、输出目录

```bat
python DATA1_DATA3_PSS音视频整合_V3_6.py --package DATA3 --data "S:\SaiKano\拆包工作\DATA3_extracted" --output "S:\SaiKano\拆包工作\DATA3_preview_test"
```

### M2V 独立提取（不填写 `--video-mode`）

```bat
python DATA1_DATA3_PSS音视频整合_V3_6.py --package DATA1 --preview-format m2v
```

### 音频诊断

```bat
python DATA1_DATA3_PSS音视频整合_V3_6.py --package DATA1 --diagnostic
```

---

## 二、目录结构

正常模式：

```text
DATA*_preview\\
├─ audio\\       还原后的 WAV 音频、PTS 记录
├─ stream\\      临时缓存，单个文件处理完成后清理
├─ log\\         运行记录、处理汇总、原始视频信息汇总
├─ _preview\\    最终预览视频
├─ _raw\\        按需生成的原始视频对照
└─ _edit\\       编辑/回封工作目录预留
```

`_raw` 生成条件沿用 V3.5：`mpg/y4m/avi/mov` 且视频模式不是 `raw`。MP4、M2V 不生成 `_raw`；`mpg + raw` 本身就是原始视频流拷贝，不重复生成。

## 三、视频处理流程

V3.6 统一以 M2V 作为视频处理的唯一源头：

1. 每个 PSS 首先从 `stream` 中提取一份临时 MPEG-2 elementary stream（M2V）。
2. `原始视频信息汇总.csv`、视频参数探测、滤镜、转码、视频流复制、音视频封装及 `_raw` 对照，全部复用这一份 M2V。
3. 音频仍由原有 PSS 私有音频解析流程独立还原为 WAV，再按目标格式封装。
4. 当前 PSS 的原始信息统计、音频处理和视频处理全部结束后，统一删除临时 M2V。

每个 PSS 只提取一次临时 M2V；`stream` 仍是缓存区，不作为永久素材库。`--preview-format m2v` 仍按原有独立模式，将 M2V 复制到 `_preview`。

## 四、视频模式

| `--video-mode` | 处理方式 | 输出帧率 |
|---|---|---:|
| `raw` | 原始视频流，不去隔行、不做 IVTC | 原始帧率 |
| `bwdif-frame` | BWDIF 按帧去隔行 | 通常约 29.97fps |
| `bwdif-field` | BWDIF 按场输出 | 通常约 59.94fps |
| `yadif-frame` | YADIF 按帧去隔行 | 通常约 29.97fps |
| `ivtc` | `fieldmatch,decimate` | 23.976fps（24000/1001） |

默认视频模式为 `raw`。IVTC 不自动补帧到 29.97fps。

## 五、预览格式

| 格式 | 输出编码/封装 | 音轨 | 限制 |
|---|---|---|---|
| `mpg` | MPEG-2 Program Stream | WAV 转 MP2 | 全部视频模式 |
| `mp4` | H.264 | WAV 转 AAC | 全部视频模式 |
| `y4m` | YUV4MPEG / rawvideo，YUV420P | 不封装音轨 | 仅 IVTC；无码率上限 |
| `avi` | UTVideo，YUV420P + PCM | WAV 转 PCM | 仅 IVTC；无码率上限 |
| `mov` | ProRes 422 HQ，YUV422P10LE + PCM | WAV 转 PCM | 仅 IVTC；无码率上限；写入 BT.709 色彩元数据 |
| `m2v` | 原始 MPEG-2 elementary stream | 无 | 独立模式，不接受 `--video-mode` |

MOV/AVI/Y4M 是供后期编辑使用的中间格式，不设置目标视频码率上限；命令行显示“码率限制=无”，处理汇总中的目标码率留空。MPG 以 M2V 原始平均码率为基准，MP4 使用较低的 0.5 倍基准，再按输出帧率比例调整。M2V 是原始流拷贝，不计算目标码率。

### IVTC 编辑中间格式的编码参数

三种编辑格式均使用 `fieldmatch,decimate`，输出帧率约为 23.976fps，不设置目标码率上限：

- Y4M：`rawvideo`，`yuv420p`，`yuv4mpegpipe`。
- AVI：`utvideo`，`yuv420p`，音频为 `pcm_s16le`。
- MOV：`prores_ks`，`-profile:v 3`，`yuv422p10le`，音频为 `pcm_s16le`；并写入 `bt709` 的 colorspace、color_primaries、color_trc 元数据。

MOV 的 BT.709 参数是色彩元数据标记，不代表脚本额外执行了像素色彩空间转换。

## 六、音频路线

| `--audio-route` | 工作方式 |
|---|---|
| `reorder`（默认） | 解析 PSS 私有音频结构，按声道块重排生成 WAV |
| `ffmpeg` | 还原私有候选流后，使用 FFmpeg ADS 解码生成 WAV |

- MPG：WAV → MP2（192 kbps）。
- MP4：WAV → AAC（192 kbps）。
- AVI/MOV：WAV → PCM S16LE。
- Y4M/M2V：不封装音频，WAV 单独保存在 `audio/`。
- 音频有效时长上限以原始 PSS 拆出的音频时长为准。长于上限则裁切；短于上限则保留，不补静音、不延长，也不改变播放速度。

## 七、处理汇总.csv

文件位置：

```text
<输出目录>\\log\\处理汇总.csv
```

保留原有统计字段，并仅增加两项：

| 新增字段 | 说明 |
|---|---|
| 预览文件 | 成功生成的预览文件相对输出目录路径 |
| 预览文件大小字节 | 最终预览文件大小，单位字节 |

处理失败或没有生成预览文件时，这两项留空。`原始视频信息汇总.csv` 维持原有简表字段，不作大幅调整。

## 八、参数说明

| 参数 | 支持值 | 默认值 | 说明 |
|---|---|---|---|
| `--package` | `DATA1`、`DATA3` | 运行时选择 | 目标数据包 |
| `--data` | 文件夹路径 | 根据 package 自动选择 | 输入拆包目录 |
| `--output` | 文件夹路径 | 根据 package 自动选择 | 输出目录 |
| `--ffmpeg` | ffmpeg.exe 路径 | 项目默认路径 | 同目录须有 ffprobe.exe |
| `--audio-route` | `reorder`、`ffmpeg` | `reorder` | 音频还原路线 |
| `--video-mode` | `raw`、`bwdif-frame`、`bwdif-field`、`yadif-frame`、`ivtc` | `raw` | 视频处理方式 |
| `--preview-format` | `mpg`、`mp4`、`y4m`、`avi`、`mov`、`m2v` | `mpg` | 预览格式 |
| `--diagnostic` | 开关 | 关闭 | 仅音频诊断，不生成视频 |
| `--only` | 文件名或相对路径 | 不限制 | 只处理指定 PSS |

## 九、日志与安全规则

`log/` 保留：

- `运行记录.log`
- `处理汇总.csv`
- `原始视频信息汇总.csv`
- FFmpeg/异常日志（发生时）

输出根目录如果已经存在且非空，程序会终止，不覆盖旧文件。每次测试请使用新的空输出目录。DATA1、DATA3 由同一脚本处理，通过 `--package` 选择。
