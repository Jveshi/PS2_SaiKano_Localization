SaiKano DATA1/DATA3 PSS 回封工具：双脚本配套改版

文件：
1. DATA1_DATA3_PSS批量回封工具_V1_1.py
   批量入口。新增 --reencode-scan-mode {auto,progressive,tff,bff}，并在预检和正式回封时将参数传给联合核心。

2. PSS联合回封工具_自适应码率测试版.py
   单文件回封核心。新增 --scan-mode {auto,progressive,tff,bff}；实现帧率等价容差；重新编码时设置 MPEG-2 progressive/TFF/BFF 标志，并通过 ffprobe 检查输出场序。

部署：
将两个 .py 文件放在同一个目录。批量脚本会从自身所在目录查找同名联合回封核心。
不要只替换其中一个文件；这两个文件是配套版本。

批量使用示例：
python DATA1_DATA3_PSS批量回封工具_V1_1.py --mode DATA1 --reencode-scan-mode auto
python DATA1_DATA3_PSS批量回封工具_V1_1.py --mode DATA1 --reencode-scan-mode progressive
python DATA1_DATA3_PSS批量回封工具_V1_1.py --mode DATA1 --reencode-scan-mode tff
python DATA1_DATA3_PSS批量回封工具_V1_1.py --mode DATA1 --reencode-scan-mode bff

说明：
- auto：根据对应原始 PSS 的 progressive_sequence 和 field_order 推断扫描方式。
- progressive：逐行编码。
- tff：隔行编码，上场优先。
- bff：隔行编码，下场优先。
- 扫描方式只作用于需要重新编码的素材；通过 MPG/M2V 预检的素材仍直接使用原始 MPEG-2 ES，不改写其扫描方式。
- 帧率容差为相对差异不超过 0.11%，同时仍要求输入帧率不超过 30fps。此项用于容纳 30000/1001 与 30 的常见名义帧率表示差异，不替代帧数、时长、PTS/DTS 和实机同步验证。

本轮验证：
- 两个脚本均通过 Python py_compile。
- 两个命令行 --help 正常，批量脚本和核心参数名称对应。
- 30000/1001 与 30 的帧率等价判断通过；25 与 30 不等价。
- 使用合成 MP4 和本机 FFmpeg 实际编码三种 M2V：
  progressive -> ffprobe field_order=progressive，MPEG-2 progressive_sequence=True
  tff         -> ffprobe field_order=tt，MPEG-2 progressive_sequence=False
  bff         -> ffprobe field_order=bb，MPEG-2 progressive_sequence=False

未验证：
- 未对真实 DATA1/DATA3 全批次 PSS 执行回封。
- 未进行 PCSX2 实机播放验证。
- TFF/BFF 输出标记与编码方式已验证，但逐行源素材不会凭空恢复原始隔行运动细节。
