《最终兵器彼女》DATA0 V2 / DATA0-DATA3 调查脚本（实验版）

文件：
- ResourceToolV2.py：在旧 ResourceTool.py 基础上加入已验证 flag=1、PSM=0 的 DWORD-RLE 图像解码预览。
- BuildLocalizedISOV2.py：在旧 BuildLocalizedISO.py 基础上加入该 RLE 格式回写。
- InventoryDATA0to3.py：对已解包的 DATA0-DATA3 文件树做保守签名/头部清点；未知资源原样保留，只记录，不擅自解码。
- ResourceTool.py、BuildLocalizedISO.py 原版不覆盖、不替换。

重要限制：
1. RLE 编码的 28/28 往返测试通过；这只证明像素编码逻辑，不证明游戏能加载修改后的 RLE 文件。
2. RLE 回写时保留 0x800 字节头部原样。+0x0C/+0x10 的单位/语义尚未证明统一；游戏测试前不要把 V2 产物当最终补丁。
3. 新压缩流可能比原始流大。若 .A 回封后超过 DATA0 外层条目槽位，构建器会安全报错停止，不会生成 ISO；后续需做 DATA0 重建/重新布局。
4. 第3阶段（DATA0统一版）应在 V2 游戏内测试通过后，把普通 RGBA32、RLE、.A 递归处理合并到单一资源处理器。
5. 第4阶段（DATA0-DATA3统一版）还不能称为完成：必须先对 DATA1/DATA2/DATA3 的实际文件树做 InventoryDATA0to3.py 清点，再按真实格式逐个加入 handler。媒体扩展名只是线索，不代表已确认编码。
6. 运行脚本前，先把 SaiTool.py 放在 ResourceToolV2.py 同目录；V2 脚本默认路径仍按项目原工具的参数形式传入。
