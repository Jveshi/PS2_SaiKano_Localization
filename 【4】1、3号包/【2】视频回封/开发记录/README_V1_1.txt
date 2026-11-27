SaiKano DATA1 / DATA3 PSS批量回封工具 V1.1

本版修改：
1. 修复 PTS/DTS 时间戳偏移检查过严的问题。默认容许两者推算偏移相差不超过90 ticks（1ms），以PTS为锚，统一偏移同时调整PTS和DTS。超过容许范围仍停止。
2. 时间戳校准细节写入成功报告，包括原始/复用PTS、DTS、偏移差、锚点、统一偏移。
3. 每条视频开始时显示实时简略进度；每个DATA结束后显示成功/失败/跳过统计和输出、日志目录。
4. BOTH模式下某个DATA批次预检异常时，会记录该DATA错误并继续处理另一个DATA，不再直接中断整个BOTH。
5. 中间M2V本来就在单个任务的临时目录中，任务结束自动清理；不需要额外占用stream目录。

文件：
- DATA1_DATA3_PSS批量回封工具_V1_1.py
- PSS联合回封工具_自适应码率测试版.py
- PSS视频回封工具_V1.py
- PSS音频编码核心_V1.py

放置：四个.py文件放在同一个指令集目录。
运行：
py DATA1_DATA3_PSS批量回封工具_V1_1.py --help
py DATA1_DATA3_PSS批量回封工具_V1_1.py --mode DATA1 --audio-mode external --allow-fps-conversion

注意：这仍是PSS批量回封版本，不构建DATA1/DATA3外层索引，不写ISO。ISO封装器需在确认DATA1/DATA3真实索引格式和历史构建脚本后另行开发。

首次复测建议：先归档DATA1_preview\reencode及log\reencode_log中本轮旧输出/日志，再仅测试C12_8。可用CUSTOM模式指定仅含C12_8.mp4的临时_edit目录，或者先把其余视频暂时移出_edit；不要直接覆盖已有输出。
