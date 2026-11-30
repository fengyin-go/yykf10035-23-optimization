"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import resource
from app.routers import cross_module
from app.routers import recovery

# recovery 含 /api/recovery/... 固定前缀，必须排在通用资源路由 /api/{module} 之前，
# 否则固定路径会被动态路径抢先匹配。
ROUTERS = [recovery, cross_module, resource]
