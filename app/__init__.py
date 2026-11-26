"""多段对象服务（本地磁盘后端）。

模块组成：
- config:   环境变量配置
- storage:  磁盘后端（上传/分段/对象/清单/清理）
- sweeper:  后台超时清理线程
- server:   HTTP API 与静态页面
"""

__version__ = "1.0.0"
