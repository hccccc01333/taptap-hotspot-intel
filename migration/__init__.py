"""V3 → V4 历史资产迁移包。

本包只做一件事：**只读** V3 生产库（``data/v3/agent.sqlite3``）里已有的 topic/evidence，
把它们转成 V4 可以研究的研究线索（``Candidate``）；它不打开写连接、不写 ``data/v3``、
不修改 ``agent_v3/``。真正的「研究 + 交付」由 ``scripts/v4_takeover.py`` 以子进程方式调用
``scripts/v4_e2e_run.py`` 完成，V4 状态与产物只落在 V4 的目录里。

模块边界：

- :mod:`migration.v3_bridge`：只读查询、候选去重/坏数据记录、接管状态文件读写。

术语上要分清：**接管历史资产**是把 V3 已有的线索重新交给 V4 研究一遍，不是把 V3 的数据
搬进 V4、也不是删除 V3。V3 仍是生产默认，详见 ``docs/V4.31-V3资产接管入口.md``。
"""

from __future__ import annotations

__all__ = ['v3_bridge']
