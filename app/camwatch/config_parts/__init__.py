"""Settings 的按域配置 mixin（每个文件对应一组配置项）。

这里只声明字段与默认值，不负责读取 .env 或实例化；由 camwatch/config.py
将各域 mixin 组合成唯一 Settings 类并提供 load()。
"""
