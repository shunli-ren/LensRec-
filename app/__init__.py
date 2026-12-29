"""实时屏幕翻译悬浮窗 (Screen Translator Overlay)。

模块划分：
- config            配置读写
- win32util         Win32 透明/穿透/窗口枚举/DPI 等底层封装
- capture           屏幕与窗口截图（mss / PrintWindow / Windows Graphics Capture）
- ocr               文字识别（RapidOCR / Windows OCR / Tesseract / PaddleOCR）
- translate         机器翻译（谷歌免费接口 / 大模型 API / DeepL / Argos 离线）+ 缓存
- overlay           透明置顶悬浮窗与译文绘制
- region_select     鼠标拖拽框选（翻译 / 录制 / 截图翻译 / OCR 动作条）
- recorder          自研进程内录屏引擎（v1.8.0：MP4=H.264 / WebM=VP8，异步编码队列、水印贴片缓存、墙钟时间戳音画同步）
- audio_capture     录屏音频：WASAPI 系统声音回环 + 麦克风采集、混音与 AAC/Opus 封装（v1.8.2：全局共享 PyAudio + 锁串行打开，修复多路一键录制原生崩溃）
- recorder_ui       录制指示条、录制边框、录制控制器
- master_bar        悬浮框一键控制（v1.8.1：批量控制所有选区 + 逐选区单独控制翻译/录制/截图/隐藏/收起；v1.8.2：一键录制错峰启动与排队取消状态；v1.8.4：每个选区行末独立「✕ 退出」键，只退出本选区不影响其他选区）
- session           多选区独立会话（每个选区独立悬浮窗/翻译/录屏/控制条/隐藏状态）
- snapshot          截图翻译成图（1:1 原位译文渲染/预览/钉图）与区域 OCR
- toolbox           Tools3000 风格工具箱：文本翻译、剪贴板历史
- settings_dialog   设置面板 / 日志面板
- hotkeys           全局快捷键
- controller        总装配（托盘、线程、事件编排）
- theme             v1.8.3：四边框 / 录制边框 / 外围控制条文字主题色（设置面板可自定义任意颜色）
"""

__version__ = "1.8.4"
__all__ = ["__version__"]
