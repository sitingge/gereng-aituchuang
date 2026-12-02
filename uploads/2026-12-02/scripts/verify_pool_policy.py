"""号池调度策略离线验证脚本（不依赖上游网络）。

验证四件事：
1. 429 只锁「当前模型」额度，同账号其它模型仍可用；
2. 429 后调度器把同一模型切到号池里的下一个账号；
3. 403/503 这类网络类故障不写模型额度、不产生冷却，只记故障分；
4. 连续网络故障达到阈值后进入短时规避，调度优先另一个账号；
5. 每日额度刷新时刻按配置计算（默认北京时间 16:00 = 美西 00:00）。
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("AISTUDIO_PERSIST_ROTATOR", "0")
os.environ.setdefault("AISTUDIO_PERSIST_STATS", "0")

from aistudio_api.application.account_rotator import (  # noqa: E402
    AccountRotator,
    AccountStats,
    get_pacific_date_key,
    get_quota_reset_info,
    get_seconds_until_pacific_midnight,
)
from aistudio_api.infrastructure.account.account_store import AccountMeta  # noqa: E402


class FakeStore:
    def __init__(self, accounts: list[AccountMeta]) -> None:
        self._accounts = accounts

    def list_accounts(self) -> list[AccountMeta]:
        return list(self._accounts)

    def get_account(self, account_id: str) -> AccountMeta | None:
        return next((a for a in self._accounts if a.id == account_id), None)

    def get_auth_path(self, account_id: str) -> None:  # noqa: ARG002
        return None


def meta(acc_id: str, tier: str = "Free") -> AccountMeta:
    return AccountMeta(
        id=acc_id,
        name=acc_id,
        email=f"{acc_id}@example.com",
        created_at="2026-01-01T00:00:00+00:00",
        tier=tier,
    )


def check(label: str, ok: bool, detail: str = "") -> None:
    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {label}" + (f" :: {detail}" if detail else ""))
    if not ok:
        raise SystemExit(1)


async def main() -> None:
    model_a = "gemini-3.7-flash"
    model_b = "veo-3.1"

    store = FakeStore([meta("acc_1"), meta("acc_2"), meta("acc_3")])
    rotator = AccountRotator(store)  # type: ignore[arg-type]
    rotator.record_success("acc_1", model=model_a)

    # 1) 429 只锁当前模型
    rotator.record_rate_limited("acc_1", model=model_a)
    stats: AccountStats = rotator.get_account_stats("acc_1")  # type: ignore[assignment]
    check("429 锁住当前模型", not stats.is_available(model_a))
    check("429 不影响其它模型", stats.is_available(model_b))
    check(
        "429 不产生网络故障计数",
        stats.network_faults == 0,
        f"network_faults={stats.network_faults}",
    )
    cooldown = stats.get_cooldown_remaining(model_a)
    check("429 冷却在合理区间", 0 < cooldown <= 86400, f"{cooldown:.0f}s")

    # 2) 429 后同模型切号
    nxt = await rotator.get_next_account(
        model=model_a, current_account_id="acc_1", failed_account_id="acc_1"
    )
    check(
        "429 后切换到其它账号",
        nxt is not None and nxt.id != "acc_1",
        f"next={getattr(nxt, 'id', None)}",
    )

    # 3) 网络类故障不烧额度
    rotator.record_network_fault("acc_2", model=model_a)
    st2: AccountStats = rotator.get_account_stats("acc_2")  # type: ignore[assignment]
    check("503/403 不锁模型额度", st2.is_available(model_a))
    check("503/403 冷却为 0", st2.get_cooldown_remaining(model_a) == 0.0)
    check("503/403 计入网络故障分", st2.network_faults == 1)
    day_requests = st2.get_model_daily(model_a).requests
    check("503/403 不消耗请求额度", day_requests == 0, f"requests={day_requests}")

    # 4) 连续网络故障进入规避窗口
    rotator.record_network_fault("acc_2", model=model_a)
    st2 = rotator.get_account_stats("acc_2")  # type: ignore[assignment]
    check(
        "达到阈值后进入规避窗口",
        st2.is_network_avoided(),
        f"avoid={st2.network_avoid_until - time.time():.0f}s",
    )
    picked = await rotator.get_next_account(
        model=model_a, current_account_id="acc_2", failed_account_id="acc_2"
    )
    check(
        "规避窗口内优先选其它账号",
        picked is not None and picked.id != "acc_2",
        f"next={getattr(picked, 'id', None)}",
    )

    # 单账号兜底：只剩被规避账号时仍可使用，不会彻底不可用
    single = AccountRotator(FakeStore([meta("solo")]))  # type: ignore[arg-type]
    single.record_network_fault("solo")
    single.record_network_fault("solo")
    solo_next = await single.get_next_account(model=model_a, failed_account_id="solo")
    check("单账号场景仍可兜底使用", solo_next is not None and solo_next.id == "solo")

    # 5) 额度刷新时刻
    info = get_quota_reset_info()
    check("刷新时刻为配置值", info["local_time"] == "16:00", str(info["local_time"]))
    check("时区为 Asia/Shanghai", info["timezone"] == "Asia/Shanghai")
    remain = get_seconds_until_pacific_midnight()
    check("刷新倒计时在 0~24h", 0 <= remain <= 86400, f"{remain:.0f}s")
    check("额度日期键可用", len(get_pacific_date_key()) == 10, get_pacific_date_key())
    check(
        "下次刷新时间可解析",
        bool(info.get("next_reset_beijing")),
        str(info.get("next_reset_beijing")),
    )

    print("\n全部策略校验通过。")


if __name__ == "__main__":
    asyncio.run(main())
