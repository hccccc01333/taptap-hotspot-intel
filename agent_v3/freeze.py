"""V3 交付写入冻结开关（迁移期用）。

默认关闭，不改变任何现有行为；设置 ``V3_DELIVERY_FROZEN=1`` 后，V3 的
material / assessment 写入会被拒绝，研究/情报读取不受影响。用于迁移完成后
防止旧链路在无人注意时继续写交付。
"""

from __future__ import annotations

import os

ENV_FLAG = 'V3_DELIVERY_FROZEN'
_TRUTHY = ('1', 'true', 'yes', 'on', 'enabled')


class DeliveryFrozen(RuntimeError):
    """V3 交付写入已被冻结。"""


def delivery_frozen() -> bool:
    return str(os.environ.get(ENV_FLAG, '')).strip().lower() in _TRUTHY


def require_delivery_writable() -> None:
    if delivery_frozen():
        raise DeliveryFrozen(
            f'V3 交付写入已冻结（{ENV_FLAG}=1）；迁移期请走 V4 交付链路。')


__all__ = ['DeliveryFrozen', 'ENV_FLAG', 'delivery_frozen',
           'require_delivery_writable']
