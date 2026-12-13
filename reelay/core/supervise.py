"""常驻循环的容错：偶发错误记录后继续，连续失败达到上限才抛出，让进程按容器策略重启。

只用于可以安全重试的周期任务（监控、审批超时扫描）。任务的领取与转存不用它：转存发出后落库失败时，
让进程退出、重启后按检查点只核验不重发，比带着半完成的状态继续运行更安全。
"""
from __future__ import annotations

import logging

log = logging.getLogger("reelay.supervise")

MAX_CONSECUTIVE_FAILURES = 10


class Tolerance:
    """一个循环的连续失败计数；成功一次就清零。"""

    def __init__(self, name: str, limit: int = MAX_CONSECUTIVE_FAILURES) -> None:
        self.name, self.limit, self.failures = name, limit, 0

    def ok(self) -> None:
        self.failures = 0

    def failed(self, exc: Exception) -> None:
        """记一次失败；连续失败到上限时把错误抛出（在 except 块里调用）。"""
        self.failures += 1
        if self.failures >= self.limit:
            log.error("%s连续失败 %d 次，不再重试：%s", self.name, self.failures, exc)
            raise exc
        log.warning("%s出错（连续第 %d/%d 次），稍后重试：%s", self.name, self.failures, self.limit, exc,
                    exc_info=self.failures == 1)  # 第一次带回溯，之后只记一行，免得刷屏
